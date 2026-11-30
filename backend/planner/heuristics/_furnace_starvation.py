"""24 h starvation bound for no-payback `P1` Pig-iron saves (`furnace-duty` Commit 3).

When a non-manual, non-`P0` `P1` step has no payback figure on a planet whose net Pig iron
with the Blast furnace ON cannot fund the step within 24 hours (`net_pig_on <= 0` or
`gap / net_pig_on > 24h`), and neither the Hub lender nor a planned or in-flight transport
will fund Pig iron for that planet, allow pausing the local Blast furnace for at most the
hours the save needs (`gap / gross_pig_hr`) so new/single-planet or dry-hub accounts do not
starve indefinitely.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlannedAction
from backend.planner.heuristics._cargo_helpers import _fallback_inbound_cargo_by_planet, _inbound_resource_value
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._furnace_decision import resolve_last_furnace_event

STARVATION_BOUND_HOURS: float = 24.0
STARVATION_PAUSE_BUFFER_H: float = 0.25
STARVATION_REASON_TAG: str = "24h starvation bound"


def extract_externally_funded_pig_pids(
    state: GameState,
    fleet_actions: Sequence[PlannedAction] = (),
    inbound_cargo_by_planet: Mapping[int, object] | None = None,
) -> frozenset[int]:
    """Return planet IDs that already have executable planned or in-flight Pig iron transports."""
    by_coords: dict[str, int] = {}
    valid_pids: set[int] = set()
    for p in state.planets or ():
        pid = _safe_strategy_int(p.planet_id, 0)
        if pid <= 0:
            continue
        valid_pids.add(pid)
        if norm_c := normalize_coords(p.coords or ""):
            by_coords[norm_c] = pid

    funded: set[int] = set()
    for act in fleet_actions or ():
        if act.kind != "TRANSPORT" or not act.executable_now:
            continue
        if _safe_strategy_int(getattr(act.cost, "pig_iron", 0), 0) <= 0:
            continue
        tid = _safe_strategy_int(act.target_id, 0)
        if tid > 0 and (not valid_pids or tid in valid_pids):
            funded.add(tid)
            continue
        if norm_t := normalize_coords(extract_coords_from_text(_safe_strategy_str(act.target_name)) or ""):
            if (mapped := by_coords.get(norm_t)) is not None:
                funded.add(mapped)

    inbound_map = (
        inbound_cargo_by_planet if inbound_cargo_by_planet is not None else _fallback_inbound_cargo_by_planet(state)
    )
    for raw_pid, cargo in inbound_map.items():
        pid = _safe_strategy_int(raw_pid, 0)
        if pid > 0 and _inbound_resource_value(cargo, "pig_iron") > 0:
            funded.add(pid)
    return frozenset(funded)


def starvation_pause_cap_exceeded(
    planet_id: int,
    step: PlannedAction | None,
    *,
    cur_b2_pct: int,
    gross_pig_hr: float,
    ref_now: float,
    events_map: Mapping[int, object] | None,
) -> bool:
    """Return True when a starvation-bound pause has already elapsed past the step's save duration."""
    if cur_b2_pct > 0 or step is None or gross_pig_hr <= 0.0 or ref_now <= 0.0 or not events_map:
        return False
    ev = resolve_last_furnace_event(planet_id, cooldown_map=None, events_map=events_map, was_overflow_paused=False)
    if ev is None or ev.target_pct != 0 or STARVATION_REASON_TAG not in ev.reason.lower():
        return False
    elapsed_h = (ref_now - ev.ts) / 3600.0
    if elapsed_h <= 0.0:
        return False
    cost_pig = max(0, _safe_strategy_int(getattr(step.cost, "pig_iron", 0), 0))
    gap_pig = max(0, _safe_strategy_int(getattr(step.missing, "pig_iron", 0), 0))
    ref_pig = max(cost_pig, gap_pig)
    if ref_pig <= 0:
        return False
    max_save_h = max(0.25, (float(ref_pig) / gross_pig_hr) * 1.15 + STARVATION_PAUSE_BUFFER_H)
    return elapsed_h >= max_save_h


def format_starvation_off_reason(step_lbl: str, pig_gap_i: int, save_h: float, net_pig_on: float) -> str:
    """Format the explicit throttle reason when the 24 h starvation bound allows pausing."""
    rate_txt = "net Pig <= 0" if net_pig_on <= 0.0 else "net Pig wait > 24h"
    return (
        f"AI-Planner: {step_lbl} needs {max(1, pig_gap_i):,} more Pig iron "
        f"({STARVATION_REASON_TAG}: no payback, {rate_txt}, no hub/transport funding; "
        f"pause <= {save_h:.1f}h) — disable Blast furnace"
    )


def evaluate_starvation_bound(
    step: PlannedAction | None,
    *,
    gap_pig: float,
    need_pig: float,
    gross_pig_hr: float,
    net_pig_on: float,
    bf_pig_hr: float,
    rem_h: float,
    pig_storage: int,
    externally_funded_pig: bool,
    cap_exceeded: bool,
) -> tuple[bool, float, str]:
    """Return `(allow_off, save_h, off_reason)` for the 24 h no-payback Pig starvation bound."""
    if step is None or step.priority != "P1" or step.manual_queue_id is not None:
        return False, 0.0, ""
    if gap_pig <= 0.0 or gross_pig_hr <= 0.0 or externally_funded_pig or cap_exceeded:
        return False, 0.0, ""
    if pig_storage > 0 and need_pig > float(pig_storage):
        return False, 0.0, ""
    if net_pig_on > 0.0 and (gap_pig / net_pig_on) <= STARVATION_BOUND_HOURS:
        return False, 0.0, ""

    t_off_h = gap_pig / gross_pig_hr
    if net_pig_on > 0.0 and rem_h > 0.0 and bf_pig_hr > 0.0:
        save_h = max(0.0, min(t_off_h, (gap_pig - net_pig_on * rem_h) / bf_pig_hr))
    else:
        save_h = t_off_h
    if save_h <= 0.0:
        return False, 0.0, ""

    if rem_h > 0.0:
        jit_limit = (max(float(need_pig), gap_pig) / gross_pig_hr) if net_pig_on < 0.0 else save_h
        if rem_h > jit_limit + STARVATION_PAUSE_BUFFER_H:
            return False, 0.0, ""

    step_lbl = _safe_strategy_str(step.target_name).strip() or "Upgrade"
    return True, save_h, format_starvation_off_reason(step_lbl, int(math.ceil(gap_pig)), save_h, net_pig_on)


__all__ = [
    "STARVATION_BOUND_HOURS",
    "STARVATION_PAUSE_BUFFER_H",
    "STARVATION_REASON_TAG",
    "evaluate_starvation_bound",
    "extract_externally_funded_pig_pids",
    "format_starvation_off_reason",
    "starvation_pause_cap_exceeded",
]
