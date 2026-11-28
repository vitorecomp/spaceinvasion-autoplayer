"""Idle-lab Spy technology (`r7`) safety research rule for starbase-owning accounts."""

from __future__ import annotations

from collections.abc import Mapping

from backend.core import catalog
from backend.core.catalog.formulas import RESEARCH_SPEEDUP_MAX_BASE_SECONDS
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.model import PlannedAction, Resources
from backend.planner import research_program
from backend.planner._starbase_counts import (
    _PlanetProto,
    _StateProto,
    count_docked_starbases,
    count_in_flight_starbases,
)

SPY_SAFETY_RESEARCH_KEY: str = "r7"
SPY_SAFETY_RESEARCH_ID: int = 7
SPY_SAFETY_MIN_OWNED_STARBASES: int = 10
SPY_SAFETY_REASON_PREFIX: str = "Starbase safety research:"


def _as_resources(raw: object) -> Resources:
    if isinstance(raw, Resources):
        return raw
    return Resources(
        pig_iron=max(0, coerce_int(getattr(raw, "pig_iron", 0), 0)),
        metal=max(0, coerce_int(getattr(raw, "metal", 0), 0)),
        kryptonite=max(0, coerce_int(getattr(raw, "kryptonite", 0), 0)),
        spice=max(0, coerce_int(getattr(raw, "spice", 0), 0)),
    )


def max_spy_level_under_100d_cap() -> int:
    """Return the highest Spy technology (`r7`) level whose catalog base time stays within 100 days."""
    r_info = catalog.RESEARCH_BY_ID.get(SPY_SAFETY_RESEARCH_KEY)
    levels_raw = r_info.get("levels") if isinstance(r_info, Mapping) else None
    if not isinstance(levels_raw, Mapping):
        return 0
    best = 0
    for raw_lvl, row in levels_raw.items():
        lvl = coerce_int(raw_lvl, 0)
        if lvl <= 0 or not isinstance(row, Mapping):
            continue
        base_s = coerce_finite_float(row.get("base_time_s", 0.0), 0.0)
        if 0.0 < base_s <= RESEARCH_SPEEDUP_MAX_BASE_SECONDS and lvl > best:
            best = lvl
    return best


def owned_starbases_count(state: _StateProto) -> int:
    """Return owned Imperial starbases (`docked + in_flight`) across the empire."""
    return count_docked_starbases(state) + count_in_flight_starbases(state)


def spy_safety_research_target(state: _StateProto) -> int:
    """Return Spy technology (`r7`) target level when account owns >= 10 starbases, else 0."""
    if owned_starbases_count(state) < SPY_SAFETY_MIN_OWNED_STARBASES:
        return 0
    return max_spy_level_under_100d_cap()


def spy_safety_research_needed(state: _StateProto) -> bool:
    """Return True when Spy technology (`r7`) safety research still has levels left under the 100-day cap."""
    target = spy_safety_research_target(state)
    if target <= 0:
        return False
    cur_lvl = max(0, coerce_int((state.researches or {}).get(SPY_SAFETY_RESEARCH_KEY, 0), 0))
    return cur_lvl < target


def plan_spy_safety_research_action(
    state: _StateProto,
    config: object,
    *,
    research_queue_busy: bool | None = None,
    lab_planet: _PlanetProto | None = None,
) -> PlannedAction | None:
    """Emit a P1 `RESEARCH` step for Spy technology (`r7`) when lab is idle and owned starbases >= 10."""
    owned = owned_starbases_count(state)
    if owned < SPY_SAFETY_MIN_OWNED_STARBASES:
        return None
    target_lvl = max_spy_level_under_100d_cap()
    if target_lvl <= 0:
        return None
    researches = state.researches or {}
    cur_lvl = max(0, coerce_int(researches.get(SPY_SAFETY_RESEARCH_KEY, 0), 0))
    if cur_lvl >= target_lvl:
        return None
    busy = research_program.is_research_running(state) if research_queue_busy is None else bool(research_queue_busy)
    if busy:
        return None
    lab = research_program.select_lab_planet(state) if lab_planet is None else lab_planet
    if lab is None:
        return None
    unmet = catalog.missing_prerequisites(
        "research",
        SPY_SAFETY_RESEARCH_KEY,
        buildings=lab.buildings,
        researches=researches,
    )
    if unmet:
        return None

    next_lvl = cur_lvl + 1
    r_info = catalog.RESEARCH_BY_ID.get(SPY_SAFETY_RESEARCH_KEY) or {}
    r_name = str(r_info.get("name") or "Spy technology")
    matching_offer = next(
        (
            off
            for off in (state.research_offers or ())
            if str(off.research_key or "").strip() == SPY_SAFETY_RESEARCH_KEY
            and coerce_int(off.target_level, next_lvl) == next_lvl
        ),
        None,
    )
    offer_cost = (
        _as_resources(matching_offer.cost)
        if (matching_offer is not None and not bool(matching_offer.active))
        else Resources()
    )
    cost = (
        offer_cost
        if not offer_cost.is_zero()
        else research_program.research_wiki_cost(SPY_SAFETY_RESEARCH_KEY, next_lvl)
    )
    lab_res = _as_resources(lab.resources)
    missing = lab_res.missing(cost)
    affordable = missing.is_zero() and not cost.is_zero()
    allow_research = bool(getattr(config, "allow_research", True))
    allow_multi = bool(getattr(config, "allow_multi_planet", True))
    is_remote_lab = state.active_planet_id is not None and int(lab.planet_id) != int(state.active_planet_id)
    href = (
        (str(matching_offer.research_href) or None)
        if (matching_offer is not None and bool(matching_offer.can_research) and matching_offer.research_href)
        else None
    )
    can_exec = (
        allow_research
        and (not is_remote_lab or allow_multi)
        and matching_offer is not None
        and bool(matching_offer.can_research)
        and affordable
        and href is not None
    )
    base_reason = f"{SPY_SAFETY_REASON_PREFIX} {r_name} L{next_lvl}/{target_lvl} ({owned} starbases owned, <=100d cap)"
    if not allow_research:
        reason = f"{base_reason} (research disabled)"
    elif is_remote_lab and not allow_multi:
        reason = f"{base_reason} (multi-planet disabled)"
    elif matching_offer is None or href is None:
        reason = f"{base_reason} (waiting for internalResearch on {lab.coords or lab.planet_id})"
    elif not affordable:
        reason = f"{base_reason} (waiting for resources on {lab.coords or lab.planet_id})"
    else:
        reason = base_reason

    return PlannedAction(
        priority="P1",
        kind="RESEARCH",
        planet_id=int(lab.planet_id),
        planet_coords=str(lab.coords or ""),
        target_id=SPY_SAFETY_RESEARCH_ID,
        target_name=r_name,
        target_level=next_lvl,
        cost=cost,
        missing=missing,
        reason=reason,
        executable_now=can_exec,
        action_href=href if can_exec else None,
    )


__all__ = [
    "SPY_SAFETY_MIN_OWNED_STARBASES",
    "SPY_SAFETY_REASON_PREFIX",
    "SPY_SAFETY_RESEARCH_ID",
    "SPY_SAFETY_RESEARCH_KEY",
    "max_spy_level_under_100d_cap",
    "owned_starbases_count",
    "plan_spy_safety_research_action",
    "spy_safety_research_needed",
    "spy_safety_research_target",
]
