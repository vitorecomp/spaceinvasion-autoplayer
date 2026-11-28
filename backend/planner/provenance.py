"""Plan provenance: which planner rule asked for an action, and which planned action an executed one came from.

The commander turns each planned action into an API command that carries no reason, so the action the
bridge executes says "API build command" where the plan said "AI-Planner fill #212: ...". These pure
helpers recover the link: they name the rule behind a planner reason and find, in the last live plan,
the action an executed command corresponds to.
"""

from __future__ import annotations

from collections.abc import Sequence
import re

from backend.core.model import PlannedAction
from backend.planner.ai._types import AI_FILL_REASON_PREFIX, AI_STEP_SEQ_RE
from backend.planner.heuristics._types import (
    AI_ALIEN_FLEET_TAG,
    AI_INFRA_CARGO_TAG,
    AI_PLAN_ORDER_LOAN_TAG,
    AI_RAID_CARGO_TAG,
    AI_SURPLUS_SMELT_REASON_PREFIX,
    COLONY_ESCAPE_RESERVE_TAG,
)

PLAN_TAG_FILL: str = "fill"
PLAN_TAG_PLAN_STEP: str = "plan_step"
PLAN_TAG_LOAN: str = "loan"
PLAN_TAG_PLAN_TRANSPORT: str = "plan_transport"
PLAN_TAG_INFRA_CARGO: str = "infra_cargo"
PLAN_TAG_RAID_CARGO: str = "raid_cargo"
PLAN_TAG_ALIEN_FLEET: str = "alien_fleet"
PLAN_TAG_EMPIRE_SMELT: str = "empire_smelt"
PLAN_TAG_SURPLUS_SMELT: str = "surplus_smelt"
PLAN_TAG_AI_THROTTLE: str = "ai_throttle"
PLAN_TAG_MANUAL_QUEUE: str = "manual_queue"
PLAN_TAG_STARBASE_PROGRAM: str = "starbase_program"
PLAN_TAG_HUB_CONVOY: str = "hub_convoy"
PLAN_TAG_HUB_LENDER: str = "hub_lender"
PLAN_TAG_MERCHANT: str = "merchant"
PLAN_TAG_SPACE_PASS: str = "space_pass"
PLAN_TAG_SPECIALIZATION: str = "specialization"
PLAN_TAG_EVENT_RUBBLE: str = "event_rubble"
PLAN_TAG_TELEPORTER_PROGRAM: str = "teleporter_program"
PLAN_TAG_ESCAPE_RESERVE: str = "escape_reserve"
PLAN_TAG_STORAGE_TRUTH: str = "storage_truth"
PLAN_TAG_OTHER: str = "other"

PLAN_TAGS: tuple[str, ...] = (
    PLAN_TAG_FILL,
    PLAN_TAG_PLAN_STEP,
    PLAN_TAG_LOAN,
    PLAN_TAG_PLAN_TRANSPORT,
    PLAN_TAG_INFRA_CARGO,
    PLAN_TAG_RAID_CARGO,
    PLAN_TAG_ALIEN_FLEET,
    PLAN_TAG_EMPIRE_SMELT,
    PLAN_TAG_SURPLUS_SMELT,
    PLAN_TAG_AI_THROTTLE,
    PLAN_TAG_MANUAL_QUEUE,
    PLAN_TAG_STARBASE_PROGRAM,
    PLAN_TAG_HUB_CONVOY,
    PLAN_TAG_HUB_LENDER,
    PLAN_TAG_MERCHANT,
    PLAN_TAG_SPACE_PASS,
    PLAN_TAG_SPECIALIZATION,
    PLAN_TAG_EVENT_RUBBLE,
    PLAN_TAG_TELEPORTER_PROGRAM,
    PLAN_TAG_ESCAPE_RESERVE,
    PLAN_TAG_STORAGE_TRUTH,
    PLAN_TAG_OTHER,
)

AI_EMPIRE_SMELT_REASON_PREFIX: str = "AI-Planner empire:"
_AI_REASON_PREFIX: str = "AI-Planner"
_AI_TRANSPORT_MARKER: str = "for AI-Planner"
_FILL_SEQ_RE: re.Pattern[str] = re.compile(r"^" + re.escape(AI_FILL_REASON_PREFIX) + r" #(\d+):", re.ASCII)
_ANY_STEP_SEQ_RE: re.Pattern[str] = re.compile(r"AI-Planner(?: fill)? #(\d+)", re.ASCII)
_LOAN_BORROWER_RE: re.Pattern[str] = re.compile(r"to step #(\d+)", re.ASCII)
_COORDS_RE: re.Pattern[str] = re.compile(r"(\d{1,2}):(\d{1,3}):(\d{1,2})", re.ASCII)

_SAME_TARGET_ID_KINDS: frozenset[str] = frozenset(
    {"BUILD", "DEMOLISH_BUILDING", "RESEARCH", "BUILD_SHIP", "THROTTLE_BUILDING"}
)
_DEST_PLANET_KINDS: frozenset[str] = frozenset({"TRANSPORT", "STATION"})
# A plan step that still waits for resources is listed as WAIT_RESOURCES and becomes BUILD when it can start.
_PLANNED_KINDS_FOR: dict[str, frozenset[str]] = {"BUILD": frozenset({"BUILD", "WAIT_RESOURCES"})}


def classify_plan_reason(kind: str, reason: str, *, manual_queue_id: int | None = None) -> tuple[str, int | None]:
    """Name the planner rule behind `reason` and the plan step number it carries, if any.

    The tags are checked from the most specific rule to the least: a manual queue item, a fill, a
    plan-order loan (its step number is the borrower's), a transport-fleet order, empire smelting,
    smelting ahead, a plan step, a shipment for a plan step, another AI-Planner furnace order, and `other` for
    everything the heuristic planner emits.
    """
    text = str(reason or "")
    seq_match = _ANY_STEP_SEQ_RE.search(text)
    seq = int(seq_match.group(1)) if seq_match else None
    if manual_queue_id is not None:
        return PLAN_TAG_MANUAL_QUEUE, seq
    if _FILL_SEQ_RE.match(text) or text.startswith(AI_FILL_REASON_PREFIX):
        return PLAN_TAG_FILL, seq
    if AI_PLAN_ORDER_LOAN_TAG in text:
        borrower = _LOAN_BORROWER_RE.search(text)
        return PLAN_TAG_LOAN, int(borrower.group(1)) if borrower else seq
    if AI_INFRA_CARGO_TAG in text:
        return PLAN_TAG_INFRA_CARGO, seq
    if AI_RAID_CARGO_TAG in text:
        return PLAN_TAG_RAID_CARGO, seq
    if COLONY_ESCAPE_RESERVE_TAG in text:
        return PLAN_TAG_ESCAPE_RESERVE, seq
    if AI_ALIEN_FLEET_TAG in text:
        return PLAN_TAG_ALIEN_FLEET, seq
    if text.startswith(AI_EMPIRE_SMELT_REASON_PREFIX):
        return PLAN_TAG_EMPIRE_SMELT, seq
    if text.startswith(AI_SURPLUS_SMELT_REASON_PREFIX):
        return PLAN_TAG_SURPLUS_SMELT, seq
    if AI_STEP_SEQ_RE.match(text):
        return PLAN_TAG_PLAN_STEP, seq
    if _AI_TRANSPORT_MARKER in text and str(kind or "").upper() in _DEST_PLANET_KINDS:
        return PLAN_TAG_PLAN_TRANSPORT, seq
    if text.startswith(_AI_REASON_PREFIX) and str(kind or "").upper() == "THROTTLE_BUILDING":
        return PLAN_TAG_AI_THROTTLE, seq
    if text.startswith(("Starbase program:", "Starbase capacity:", "Starbase sink:")):
        return PLAN_TAG_STARBASE_PROGRAM, seq
    if text.startswith("Teleporter experiment:"):
        return PLAN_TAG_TELEPORTER_PROGRAM, seq
    if text.startswith("Hub convoy:") and str(kind or "").upper() == "TRANSPORT":
        return PLAN_TAG_HUB_CONVOY, seq
    if text.startswith("Hub loan:") and str(kind or "").upper() == "TRANSPORT":
        return PLAN_TAG_HUB_LENDER, seq
    if str(kind or "").upper() == "MERCHANT_TRADE" or text.startswith("Merchant:"):
        return PLAN_TAG_MERCHANT, seq
    if str(kind or "").upper() == "SPACE_PASS_CLAIM" or text.startswith("Space Pass auto-claim:"):
        return PLAN_TAG_SPACE_PASS, seq
    if str(kind or "").upper() == "SPECIALIZATION_SPEND" or text.startswith("Specialization:"):
        return PLAN_TAG_SPECIALIZATION, seq
    if str(kind or "").upper() == "RECYCLE" and text.startswith("Rubblefields event:"):
        return PLAN_TAG_EVENT_RUBBLE, seq
    if text.startswith("Storage truth:"):
        return PLAN_TAG_STORAGE_TRUTH, seq
    return PLAN_TAG_OTHER, seq


def _coords_key(text: object) -> str:
    match = _COORDS_RE.search(str(text or ""))
    if match is None:
        return ""
    return f"{int(match.group(1)):02d}:{int(match.group(2)):03d}:{int(match.group(3)):02d}"


def _same_target(planned: PlannedAction, executed: PlannedAction) -> bool:
    kind = str(executed.kind or "").upper()
    if kind in _SAME_TARGET_ID_KINDS:
        return planned.target_id is not None and planned.target_id == executed.target_id
    if kind in _DEST_PLANET_KINDS and planned.target_id is not None and executed.target_id is not None:
        return planned.target_id == executed.target_id
    planned_coords = _coords_key(planned.target_name)
    executed_coords = _coords_key(executed.target_name)
    if planned_coords or executed_coords:
        return planned_coords == executed_coords
    return str(planned.target_name or "") == str(executed.target_name or "")


def find_planned_action(planned: Sequence[PlannedAction], executed: PlannedAction) -> PlannedAction | None:
    """Return the planned action `executed` came from: same kind, same colony, same target.

    Research is matched without the colony, because one research runs for the whole empire. A planned
    action that was ready to start wins over one that was waiting, and for a build the one aiming at
    the same level wins over another level of the same building. `None` when the plan held no such
    action, which is the normal case for a command the operator sent by hand.
    """
    kind = str(executed.kind or "").upper()
    if not kind:
        return None
    wanted_kinds = _PLANNED_KINDS_FOR.get(kind, frozenset({kind}))
    best: PlannedAction | None = None
    best_rank = -1
    for cand in planned:
        if cand.kind not in wanted_kinds:
            continue
        if kind != "RESEARCH" and int(cand.planet_id) != int(executed.planet_id):
            continue
        if not _same_target(cand, executed):
            continue
        rank = (4 if cand.kind == kind else 0) + (2 if cand.executable_now else 0)
        if executed.target_level is not None and cand.target_level == executed.target_level:
            rank += 1
        if rank > best_rank:
            best, best_rank = cand, rank
    return best


__all__ = [
    "AI_EMPIRE_SMELT_REASON_PREFIX",
    "PLAN_TAGS",
    "PLAN_TAG_AI_THROTTLE",
    "PLAN_TAG_ALIEN_FLEET",
    "PLAN_TAG_EMPIRE_SMELT",
    "PLAN_TAG_ESCAPE_RESERVE",
    "PLAN_TAG_EVENT_RUBBLE",
    "PLAN_TAG_FILL",
    "PLAN_TAG_HUB_CONVOY",
    "PLAN_TAG_HUB_LENDER",
    "PLAN_TAG_INFRA_CARGO",
    "PLAN_TAG_LOAN",
    "PLAN_TAG_MANUAL_QUEUE",
    "PLAN_TAG_OTHER",
    "PLAN_TAG_PLAN_STEP",
    "PLAN_TAG_PLAN_TRANSPORT",
    "PLAN_TAG_RAID_CARGO",
    "PLAN_TAG_SPECIALIZATION",
    "PLAN_TAG_STORAGE_TRUTH",
    "PLAN_TAG_SURPLUS_SMELT",
    "PLAN_TAG_TELEPORTER_PROGRAM",
    "classify_plan_reason",
    "find_planned_action",
]
