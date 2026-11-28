"""Fixed ordered Research Program enforcement shared across planners.

While incomplete and enabled, the bot advances:
``r6`` (Warp engine -> 10), ``r13`` (Graviton technology -> 10),
``r15`` (Black hole research -> 2), ``r14`` (Teleportation -> 6)
before starting any other research in either rule-based or AI-Planner mode.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Protocol, TypeVar, runtime_checkable

from backend.core import catalog
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import PlannedAction, Resources, normalize_planet_type
from backend.core.planet_limit import should_latch_program_phase
from backend.core.research_queue_state import is_research_slot_busy
from backend.core.ship_timing import ship_unit_build_seconds

RESEARCH_PROGRAM_ENABLED: bool = True
RESEARCH_PROGRAM_REASON_PREFIX: str = "Research program:"
RESEARCH_PROGRAM_TARGETS: tuple[tuple[str, int], ...] = (
    ("r6", 10),
    ("r13", 10),
    ("r15", 2),
    ("r14", 6),
)
# Teleporter experiment exemption: Teleportation (`r14`) stays exempt from end-date cutoff.
TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS: frozenset[str] = frozenset({"r14"})


class _ResourcesProto(Protocol):
    @property
    def pig_iron(self) -> int: ...
    @property
    def metal(self) -> int: ...
    @property
    def kryptonite(self) -> int: ...
    @property
    def spice(self) -> int: ...


class _OfferProto(Protocol):
    @property
    def research_key(self) -> str: ...
    @property
    def target_level(self) -> int | None: ...
    @property
    def cost(self) -> _ResourcesProto: ...
    @property
    def can_research(self) -> bool: ...
    @property
    def active(self) -> bool: ...
    @property
    def research_href(self) -> str | None: ...


class _QueueProto(Protocol):
    @property
    def category(self) -> str: ...


@runtime_checkable
class _AllowResearchProto(Protocol):
    @property
    def allow_research(self) -> bool: ...


@runtime_checkable
class _AllowMultiPlanetProto(Protocol):
    @property
    def allow_multi_planet(self) -> bool: ...


def program_phase_active(state: _StateProto, config: object | None = None) -> bool:
    """Return True when the program switch is on and latched or normal planets meet `min(max_planets, effective)`."""
    return bool(RESEARCH_PROGRAM_ENABLED) and should_latch_program_phase(state, config)


class _PlanetProto(Protocol):
    @property
    def planet_id(self) -> int: ...
    @property
    def coords(self) -> str: ...
    @property
    def planet_type(self) -> str: ...
    @property
    def buildings(self) -> Mapping[str, int]: ...
    @property
    def resources(self) -> _ResourcesProto: ...

    def building_level(self, building_id: int) -> int: ...


class _StateProto(Protocol):
    @property
    def planets(self) -> Sequence[_PlanetProto]: ...
    @property
    def active_planet_id(self) -> int | None: ...
    @property
    def researches(self) -> Mapping[str, int]: ...
    @property
    def research_offers(self) -> Sequence[_OfferProto]: ...
    @property
    def active_queues(self) -> Sequence[_QueueProto]: ...


_PlanetT = TypeVar("_PlanetT", bound=_PlanetProto)


@dataclass(frozen=True)
class ProgramResearchStep:
    """Next eligible research upgrade mandated by the ordered research program."""

    key: str
    research_id: int
    name: str
    current_level: int
    next_level: int
    target_level: int
    reason: str
    cost: Resources


def _as_resources(raw: _ResourcesProto | None) -> Resources:
    if raw is None:
        return Resources()
    return Resources(
        pig_iron=max(0, coerce_int(raw.pig_iron, 0)),
        metal=max(0, coerce_int(raw.metal, 0)),
        kryptonite=max(0, coerce_int(raw.kryptonite, 0)),
        spice=max(0, coerce_int(raw.spice, 0)),
    )


def _resources_from_mapping(cost_map: Mapping[str, object]) -> Resources:
    return Resources(
        pig_iron=max(0, coerce_int(cost_map.get("pig_iron", 0), 0)),
        metal=max(0, coerce_int(cost_map.get("metal", 0), 0)),
        kryptonite=max(0, coerce_int(cost_map.get("kryptonite", 0), 0)),
        spice=max(0, coerce_int(cost_map.get("spice", 0), 0)),
    )


def _normal_planet_count(state: _StateProto) -> int:
    return sum(1 for p in (state.planets or ()) if normalize_planet_type(p.planet_type) == "normal")


def program_is_complete(researches: Mapping[str, int] | None) -> bool:
    """Return True when the rule is off or every target level in the program is already met."""
    if not RESEARCH_PROGRAM_ENABLED:
        return True
    res_map = researches or {}
    return all(max(0, coerce_int(res_map.get(rkey, 0), 0)) >= target for rkey, target in RESEARCH_PROGRAM_TARGETS)


def _b17_r2_target(state: _StateProto, config: object | None, *, now_ts: float | None = None) -> int:
    if not RESEARCH_PROGRAM_ENABLED or config is None:
        return 0
    from backend.planner._starbase_capacity import b17_energy_tech_target

    return b17_energy_tech_target(state, config, now_ts=now_ts)


def research_level_hours(lab_b8: int, speedup: float, rkey: str, lvl: int) -> float:
    """Return duration in hours for researching ``rkey`` at level ``lvl`` with Research Lab ``lab_b8``."""
    r_info = catalog.RESEARCH_BY_ID.get(rkey) or {}
    levels = r_info.get("levels") if isinstance(r_info, Mapping) else None
    row = levels.get(lvl) if isinstance(levels, Mapping) else None
    base_s = coerce_finite_float(row.get("base_time_s") if isinstance(row, Mapping) else None, 0.0)
    if base_s <= 0.0:
        return 0.0
    return catalog.research_seconds(base_s, max(1, lab_b8), max(1.0, speedup)) / 3600.0


def _research_level_hours(lab_b8: int, speedup: float, rkey: str, lvl: int) -> float:
    return research_level_hours(lab_b8, speedup, rkey, lvl)


def _starbase_unlock_total_hours(state: _StateProto, lab_planet: _PlanetProto, config: object | None) -> float:
    researches = state.researches or {}
    lab_b8 = max(1, lab_planet.building_level(8))
    speedup = max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    res_h = 0.0
    for rk, tgt in RESEARCH_PROGRAM_TARGETS[:3]:
        cur = max(0, coerce_int(researches.get(rk, 0), 0))
        for lvl in range(cur + 1, tgt + 1):
            res_h += _research_level_hours(lab_b8, speedup, rk, lvl)
    min_wf = max(1, coerce_int(getattr(config, "starbase_min_weapons_factory_level", 13), 13))
    normal = [p for p in (state.planets or ()) if normalize_planet_type(p.planet_type) == "normal"]
    b17_best = max((p.building_level(17) for p in normal), default=0)
    b9_best = max(min_wf, *(p.building_level(9) for p in normal))
    s16_s = ship_unit_build_seconds(16, wf_level=b9_best, micro_level=b17_best, speedup=speedup)
    s16_h = (s16_s / 3600.0) if (s16_s is not None and s16_s > 0.0) else 0.0
    return res_h + s16_h


def _step_allowed_under_end_date(
    state: _StateProto,
    lab_planet: _PlanetProto,
    config: object | None,
    step: ProgramResearchStep | None,
    *,
    root_key: str = "",
    now_ts: float | None = None,
) -> bool:
    if step is None:
        return False
    if step.key in TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS or root_key in TELEPORTER_EXPERIMENT_EXEMPT_RESEARCH_KEYS:
        # Teleporter experiment exemption: Teleportation (`r14`) and its prereqs never stop at end date.
        return True
    rem_end_h = resolve_remaining_end_hours(state, config, now_ts=now_ts)
    if rem_end_h is None:
        return True
    if rem_end_h <= 0.0:
        return False
    lab_b8 = max(1, lab_planet.building_level(8))
    speedup = max(1.0, coerce_finite_float(getattr(state, "speedup_factor", 1.0), 1.0))
    step_h = _research_level_hours(lab_b8, speedup, step.key, step.next_level)
    if step_h > rem_end_h + 1e-6:
        return False
    if step.key in ("r6", "r13", "r15") and _starbase_unlock_total_hours(state, lab_planet, config) > rem_end_h + 1e-6:
        return False
    return True


def _resolve_r2_step(state: _StateProto, lab_planet: _PlanetProto) -> ProgramResearchStep | None:
    researches = state.researches or {}
    r_info = catalog.RESEARCH_BY_ID.get("r2") or {}
    root_name = str(r_info.get("name") or "Energy technology")
    return _resolve_entry_step(
        state,
        lab_planet,
        "r2",
        10,
        researches,
        root_goal_name=root_name,
        is_prereq=False,
        visited=frozenset(),
    )


def program_blocks_other_research(
    state: _StateProto,
    config: object | None = None,
    *,
    now_ts: float | None = None,
) -> bool:
    """Return True when the Research Program is active and has an actionable step to enforce."""
    if not program_phase_active(state, config):
        return False
    lab = select_lab_planet(state)
    if lab is None:
        return False
    if not program_is_complete(state.researches):
        step = select_next_program_step(state, lab, config=config, now_ts=now_ts)
        if step is not None:
            return True
    if _b17_r2_target(state, config, now_ts=now_ts) >= 10:
        r2_step = _resolve_r2_step(state, lab)
        return _step_allowed_under_end_date(state, lab, config, r2_step, now_ts=now_ts)
    return False


def is_research_running(state: _StateProto, *, now_ts: float | None = None) -> bool:
    """Return True when any unexpired account research queue job or active offer is already running."""
    return is_research_slot_busy(state, now_ts=now_ts)


def select_lab_planet(state: _StateProto, planets: Sequence[_PlanetT] | None = None) -> _PlanetT | None:
    """Return the highest-Research-Lab (`b8 >= 1`) non-raid planet (active planet breaks ties)."""
    source = state.planets if planets is None else planets
    eligible = [p for p in (source or ()) if normalize_planet_type(p.planet_type) != "raid"]
    if not eligible:
        return None
    active_pid = state.active_planet_id
    best = max(
        eligible,
        key=lambda p: (
            p.building_level(8),
            1 if (active_pid is not None and int(p.planet_id) == int(active_pid)) else 0,
        ),
    )
    return best if best.building_level(8) >= 1 else None  # type: ignore[return-value]


def research_wiki_cost(rkey: str, level: int) -> Resources:
    """Return the catalog resource cost for `rkey` at `level`."""
    r_info = catalog.RESEARCH_BY_ID.get(rkey)
    levels_raw = r_info.get("levels") if isinstance(r_info, Mapping) else None
    lvl_row = levels_raw.get(level) if isinstance(levels_raw, Mapping) else None
    cost_raw = lvl_row.get("cost") if isinstance(lvl_row, Mapping) else None
    return _resources_from_mapping(cost_raw) if isinstance(cost_raw, Mapping) else Resources()


def resolve_program_step_cost(
    state: _StateProto,
    lab_planet: _PlanetProto,
    rkey: str,
    next_level: int,
) -> tuple[Resources, _OfferProto | None]:
    """Return `(cost, matching_active_offer)` preferring live active-planet offer pricing when present."""
    is_lab_active = state.active_planet_id is not None and int(lab_planet.planet_id) == int(state.active_planet_id)
    matching_offer: _OfferProto | None = None
    if is_lab_active:
        for off in state.research_offers or ():
            if str(off.research_key or "").strip() == rkey:
                matching_offer = off
                break
    if (
        matching_offer is not None
        and not bool(matching_offer.active)
        and coerce_int(matching_offer.target_level, next_level) == next_level
        and not (off_cost := _as_resources(matching_offer.cost)).is_zero()
    ):
        return off_cost, matching_offer
    return research_wiki_cost(rkey, next_level), matching_offer


def _step_for_research(
    state: _StateProto,
    lab_planet: _PlanetProto,
    rkey: str,
    target_lvl: int,
    cur_lvl: int,
    *,
    goal_name: str | None,
) -> ProgramResearchStep:
    next_lvl = cur_lvl + 1
    r_info = catalog.RESEARCH_BY_ID.get(rkey) or {}
    r_name = str(r_info.get("name") or rkey)
    rid_num = int(rkey[1:])
    cost, _ = resolve_program_step_cost(state, lab_planet, rkey, next_lvl)
    if goal_name is None:
        reason = f"{RESEARCH_PROGRAM_REASON_PREFIX} {r_name} L{next_lvl}/{target_lvl}"
    else:
        reason = f"{RESEARCH_PROGRAM_REASON_PREFIX} {r_name} L{next_lvl}/{target_lvl} (needed for {goal_name})"
    return ProgramResearchStep(
        key=rkey,
        research_id=rid_num,
        name=r_name,
        current_level=cur_lvl,
        next_level=next_lvl,
        target_level=target_lvl,
        reason=reason,
        cost=cost,
    )


def _resolve_entry_step(
    state: _StateProto,
    lab_planet: _PlanetProto,
    rkey: str,
    target_lvl: int,
    researches: Mapping[str, int],
    *,
    root_goal_name: str,
    is_prereq: bool,
    visited: frozenset[str],
) -> ProgramResearchStep | None:
    if rkey in visited:
        return None
    cur_lvl = max(0, coerce_int(researches.get(rkey, 0), 0))
    if cur_lvl >= target_lvl:
        return None
    path = visited | {rkey}
    unmet = catalog.missing_prerequisites("research", rkey, buildings=lab_planet.buildings, researches=researches)
    if not unmet:
        return _step_for_research(
            state,
            lab_planet,
            rkey,
            target_lvl,
            cur_lvl,
            goal_name=root_goal_name if is_prereq else None,
        )
    for req in unmet:
        if req.get("category") != "research":
            continue
        req_info = catalog.resolve_unit("research", req.get("slug"))
        req_key = str((req_info or {}).get("id") or "")
        req_lvl = max(1, coerce_int(req.get("required"), 1))
        if not req_key:
            continue
        step = _resolve_entry_step(
            state,
            lab_planet,
            req_key,
            req_lvl,
            researches,
            root_goal_name=root_goal_name,
            is_prereq=True,
            visited=path,
        )
        if step is not None:
            return step
    return None


def _resolve_targets_step(
    state: _StateProto,
    lab_planet: _PlanetProto,
    targets: Sequence[tuple[str, int]],
    *,
    config: object | None = None,
    now_ts: float | None = None,
) -> ProgramResearchStep | None:
    researches = state.researches or {}
    for rkey, target_lvl in targets:
        cur_lvl = max(0, coerce_int(researches.get(rkey, 0), 0))
        if cur_lvl >= target_lvl:
            continue
        r_info = catalog.RESEARCH_BY_ID.get(rkey) or {}
        root_name = str(r_info.get("name") or rkey)
        step = _resolve_entry_step(
            state,
            lab_planet,
            rkey,
            target_lvl,
            researches,
            root_goal_name=root_name,
            is_prereq=False,
            visited=frozenset(),
        )
        if step is not None and (
            config is None
            or _step_allowed_under_end_date(state, lab_planet, config, step, root_key=rkey, now_ts=now_ts)
        ):
            return step
    return None


def select_next_program_step(
    state: _StateProto,
    lab_planet: _PlanetProto,
    *,
    config: object | None = None,
    now_ts: float | None = None,
) -> ProgramResearchStep | None:
    """Return the next program step (including deepest missing research prereq) startable on `lab_planet`."""
    if not RESEARCH_PROGRAM_ENABLED:
        return None
    return _resolve_targets_step(state, lab_planet, RESEARCH_PROGRAM_TARGETS, config=config, now_ts=now_ts)


def _build_program_action_for_step(
    state: _StateProto,
    config: object,
    lab: _PlanetProto,
    prog: ProgramResearchStep,
) -> PlannedAction:
    cost, offer = resolve_program_step_cost(state, lab, prog.key, prog.next_level)
    lab_res = _as_resources(lab.resources)
    missing = lab_res.missing(cost)
    affordable = missing.is_zero() and not cost.is_zero()
    allow_research = bool(config.allow_research) if isinstance(config, _AllowResearchProto) else True
    allow_multi = bool(config.allow_multi_planet) if isinstance(config, _AllowMultiPlanetProto) else True
    is_lab_active = state.active_planet_id is not None and int(lab.planet_id) == int(state.active_planet_id)
    is_remote_lab = state.active_planet_id is not None and int(lab.planet_id) != int(state.active_planet_id)

    if is_lab_active and offer is not None and coerce_int(offer.target_level, prog.next_level) == prog.next_level:
        can_exec = allow_research and bool(offer.can_research) and affordable
        href = (str(offer.research_href) or None) if (can_exec and offer.research_href) else None
    else:
        can_exec = allow_research and (not is_remote_lab or allow_multi) and affordable
        href = None

    if not allow_research:
        out_reason = f"{prog.reason} (research disabled)"
    elif is_remote_lab and not allow_multi:
        out_reason = f"{prog.reason} (multi-planet disabled)"
    else:
        out_reason = prog.reason

    return PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=int(lab.planet_id),
        planet_coords=str(lab.coords or ""),
        target_id=prog.research_id,
        target_name=prog.name,
        target_level=prog.next_level,
        cost=cost,
        missing=missing,
        reason=out_reason,
        executable_now=can_exec,
        action_href=href,
    )


def plan_program_research_action(
    state: _StateProto,
    config: object,
    *,
    research_queue_busy: bool | None = None,
    lab_planet: _PlanetProto | None = None,
    now_ts: float | None = None,
) -> PlannedAction | None:
    """Build a P1 `RESEARCH` action for the next eligible program entry when no research is running."""
    if not program_phase_active(state, config):
        return None
    need_r2_for_b17 = _b17_r2_target(state, config, now_ts=now_ts) >= 10
    if program_is_complete(state.researches) and not need_r2_for_b17:
        return None
    busy = is_research_running(state, now_ts=now_ts) if research_queue_busy is None else bool(research_queue_busy)
    if busy:
        return None
    lab = select_lab_planet(state) if lab_planet is None else lab_planet
    if lab is None:
        return None

    if not need_r2_for_b17:
        prog = select_next_program_step(state, lab, config=config, now_ts=now_ts)
        return _build_program_action_for_step(state, config, lab, prog) if prog is not None else None

    # With hub b17 selected: keep unlock milestones (r6/r13/r15) first, run r2->10 after r15>=2 (or while lab is idle).
    pre_step = _resolve_targets_step(state, lab, RESEARCH_PROGRAM_TARGETS[:3], config=config, now_ts=now_ts)
    raw_r2_step = _resolve_r2_step(state, lab)
    r2_step = raw_r2_step if _step_allowed_under_end_date(state, lab, config, raw_r2_step, now_ts=now_ts) else None
    if pre_step is not None:
        pre_act = _build_program_action_for_step(state, config, lab, pre_step)
        if pre_act.executable_now:
            return pre_act
        if r2_step is not None:
            r2_act = _build_program_action_for_step(state, config, lab, r2_step)
            if r2_act.executable_now:
                return r2_act
        return pre_act
    if r2_step is not None:
        return _build_program_action_for_step(state, config, lab, r2_step)
    post_step = _resolve_targets_step(state, lab, RESEARCH_PROGRAM_TARGETS[3:], config=config, now_ts=now_ts)
    return _build_program_action_for_step(state, config, lab, post_step) if post_step is not None else None
