"""Starbase-unlock payback staging rules and pre-unlock shipyard quota filters (leaf module)."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.core._model_helpers import normalize_planet_type
from backend.core._shipyard_ledger_parse import is_shipyard_queue_job, queue_job_ship_id_and_count
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.event_rules import resolve_rubblefields_event_state
from backend.core.planet_limit import should_latch_program_phase

PRE_STARBASE_PAYBACK_DAYS: float = 14.0
STARBASE_UNLOCK_PAYBACK_DAYS: float = 30.0
STARBASE_PAYBACK_META_KEY: str = "starbase_payback_unlocked"

_STARBASE_SHIP_ID: int = 16
_STARBASE_SHIP_KEY: str = "s16"
_BLACK_HOLE_KEY: str = "r15"
_BLACK_HOLE_REQUIRED_LEVEL: int = 2
_STARBASE_MIN_WF_LEVEL: int = 13

_GATED_PROFILES: frozenset[str] = frozenset({"autonomous", "new_account"})
_PRE_CAP_UTILITY_CAPS: Mapping[str, int] = {
    "small-fighter": 4,
    "small-transport": 4,
    "big-transport": 4,
    "large-transport": 4,
    "spy-probe": 4,
    "colony-ship": 1,
    "solar-cells": 1_000_000_000,
}


def has_starbase_ordered_or_docked(state: object | None) -> bool:
    """Return True when any non-raid planet holds a docked or queued Imperial starbase (`s16`)."""
    if state is None:
        return False
    for planet in getattr(state, "planets", ()) or ():
        if normalize_planet_type(planet) == "raid":
            continue
        ships = getattr(planet, "ships", None)
        if isinstance(ships, Mapping) and coerce_int(ships.get(_STARBASE_SHIP_KEY, 0), 0) >= 1:
            return True
    for job in getattr(state, "active_queues", ()) or ():
        if not is_shipyard_queue_job(job):
            continue
        sid, qty = queue_job_ship_id_and_count(job)
        if sid == _STARBASE_SHIP_ID and (qty is None or qty >= 1):
            return True
    return False


def is_starbase_unlocked(state: object | None) -> bool:
    """Return True when Imperial starbase (`s16`) is docked/queued OR `r15 >= 2` and Hub/WF `b9 >= 13`."""
    if state is None:
        return False
    if has_starbase_ordered_or_docked(state):
        return True
    researches = getattr(state, "researches", None)
    r15_lvl = coerce_int(researches.get(_BLACK_HOLE_KEY, 0), 0) if isinstance(researches, Mapping) else 0
    if r15_lvl < _BLACK_HOLE_REQUIRED_LEVEL:
        return False
    for planet in getattr(state, "planets", ()) or ():
        if normalize_planet_type(planet) == "raid":
            continue
        bldgs = getattr(planet, "buildings", None)
        b9_lvl = coerce_int(bldgs.get("b9", 0), 0) if isinstance(bldgs, Mapping) else 0
        if b9_lvl >= _STARBASE_MIN_WF_LEVEL:
            return True
    return False


def should_advance_starbase_payback(
    state: object | None,
    cfg: object | None,
    *,
    already_promoted: bool = False,
) -> bool:
    """Return True when an unlocked `autonomous`/`new_account` empire should step `payback_window_days` 14 -> 30."""
    if already_promoted or state is None or cfg is None:
        return False
    prof = str(getattr(cfg, "autonomy_profile", "") or "").strip().lower()
    if prof not in _GATED_PROFILES:
        return False
    pb = coerce_finite_float(getattr(cfg, "payback_window_days", PRE_STARBASE_PAYBACK_DAYS), PRE_STARBASE_PAYBACK_DAYS)
    if not math.isclose(pb, PRE_STARBASE_PAYBACK_DAYS, rel_tol=0.0, abs_tol=1e-6):
        return False
    return is_starbase_unlocked(state)


def _is_rubblefields_active(state: object | None, config: object | None, *, now_ts: float | None = None) -> bool:
    if state is None or config is None:
        return False
    ev_state = resolve_rubblefields_event_state(state, config, now_ts=now_ts)
    return bool(ev_state.get("active"))


def effective_shipyard_targets_for_state(
    state: object | None,
    config: object | None,
    targets: Mapping[str, int],
    *,
    now_ts: float | None = None,
) -> dict[str, int]:
    """Filter `autonomous`/`new_account` shipyard targets before cap / `s16` build to avoid combat/research traps."""
    out = {str(k): max(0, int(v)) for k, v in targets.items()}
    if state is None or config is None:
        return out
    prof = str(getattr(config, "autonomy_profile", "") or "").strip().lower()
    if prof not in _GATED_PROFILES or not bool(getattr(config, "starbase_program_enabled", True)):
        return out
    if has_starbase_ordered_or_docked(state):
        return out

    program_latched = should_latch_program_phase(state, config, now_ts=now_ts)
    rubble_on = _is_rubblefields_active(state, config, now_ts=now_ts)
    if program_latched:
        # At planet cap racing r15=2 -> b9=13 -> first s16: yield static quota builds (keep active Rubble event only).
        return {k: v for k, v in out.items() if (k == "recycler" and rubble_on and v > 0)}

    # Pre-planet-cap: allow starter utility hulls only; defer heavy combat ships (`r5, r8, r9, r10, r11, r12`) and
    # premature `transmitter`/`recycler` prerequisite locks until planet cap + Starbase unlock.
    filtered: dict[str, int] = {}
    for slug, cnt in out.items():
        if cnt <= 0:
            continue
        if slug in _PRE_CAP_UTILITY_CAPS:
            cap = _PRE_CAP_UTILITY_CAPS[slug]
            eff_v = min(cnt, cap)
            if eff_v > 0:
                filtered[slug] = eff_v
        elif slug == "recycler" and rubble_on:
            filtered[slug] = min(cnt, 2)
    return filtered


__all__ = [
    "PRE_STARBASE_PAYBACK_DAYS",
    "STARBASE_PAYBACK_META_KEY",
    "STARBASE_UNLOCK_PAYBACK_DAYS",
    "effective_shipyard_targets_for_state",
    "has_starbase_ordered_or_docked",
    "is_starbase_unlocked",
    "should_advance_starbase_payback",
]
