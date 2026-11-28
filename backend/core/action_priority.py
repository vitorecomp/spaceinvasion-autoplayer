"""Shared value-based action tiering and Commander tick ranking helpers (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math
import re
from typing import Protocol

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import extract_coords_from_text
from backend.core.event_rules import RUBBLE_EVENT_PREFIX, resolve_rubblefields_event_state

_PARALLEL_BUILD_KINDS: frozenset[str] = frozenset({"BUILD", "DEMOLISH_BUILDING"})
_TIER4_ECON_KINDS: frozenset[str] = frozenset(
    {"BUILD", "DEMOLISH_BUILDING", "RESEARCH", "WAIT_RESOURCES", "THROTTLE_BUILDING", "SPACE_PASS_CLAIM"}
)
_YARDSTICK_MIN_HISTORY_ROWS: int = 5
P1_RECYCLE_STREAK_MAX: int = 2
P1_RECYCLE_R_HI_MULTIPLIER: float = 2.0
_BUILDER_UNBLOCK_P1_KINDS: frozenset[str] = frozenset(
    {
        "ESCAPE_FLIGHT",
        "RECALL_FLEET",
        "BUILD",
        "DEMOLISH_BUILDING",
        "RESEARCH",
        "BUILD_SHIP",
        "MERCHANT_TRADE",
        "TRANSPORT",
        "COLONIZE",
        "CLAIM_TUTORIAL",
        "ABANDON_COLONY",
        "SPECIALIZATION_SPEND",
    }
)
_PRIO_RANK: dict[str, int] = {"P0": 0, "P1": 1, "P2": 2, "P3": 3}
_RPH_RE = re.compile(r"([0-9][0-9,\._]*)\s*res/h\b", re.IGNORECASE | re.ASCII)
_STARBASE_SINK_QUEUE_RE = re.compile(
    r"queue\s+([0-9]+(?:\.[0-9]+)?)\s*h\s*->[^,\n]*?\bof\s+([0-9]+(?:\.[0-9]+)?)\s*h\s*horizon",
    re.IGNORECASE | re.ASCII,
)


class ActionPriorityLike(Protocol):
    """Minimal structural action surface required for tiering and tick ranking."""

    @property
    def priority(self) -> str: ...

    @property
    def kind(self) -> str: ...

    @property
    def planet_id(self) -> int: ...

    @property
    def reason(self) -> str: ...

    @property
    def target_name(self) -> str: ...

    @property
    def manual_queue_id(self) -> int | None: ...

    @property
    def executable_now(self) -> bool: ...


def is_emergency_throttle_reason(reason: object) -> bool:
    """Return True when a Blast furnace throttle is an emergency (negative energy / metal overflow)."""
    rsn_l = str(reason or "").lower()
    return "negative energy" in rsn_l or "metal storage full" in rsn_l or "metal overflow cleared" in rsn_l


def collect_waiting_raid_coords(actions: Sequence[ActionPriorityLike]) -> frozenset[str]:
    """Return normalized coordinates of planned `ATTACK` actions currently waiting (not executable now)."""
    coords: set[str] = set()
    for act in actions:
        if str(act.kind or "").strip().upper() != "ATTACK" or bool(act.executable_now):
            continue
        norm = extract_coords_from_text(str(act.target_name or ""))
        if norm:
            coords.add(norm)
    return frozenset(coords)


def is_pre_raid_safety_spy(
    act: ActionPriorityLike,
    *,
    waiting_raid_coords: frozenset[str] = frozenset(),
) -> bool:
    """Return True when `SPY` is a pre-raid safety spy that a planned raid waits on (not a re-spy/discovery spy)."""
    if str(act.kind or "").strip().upper() != "SPY":
        return False
    rsn_l = str(act.reason or "").lower()
    tname_l = str(act.target_name or "").lower()
    if "free slot" in tname_l or "uninhabited" in rsn_l or "colon" in rsn_l:
        return False
    if "pre-raid" in rsn_l or "safety spy" in rsn_l or "tutorial spy" in rsn_l:
        return True
    if waiting_raid_coords:
        norm = extract_coords_from_text(str(act.target_name or ""))
        if norm and norm in waiting_raid_coords:
            return True
    return False


def extract_attack_rph(act: ActionPriorityLike) -> float:
    """Parse expected loot per round-trip hour (`res/h`) from an `ATTACK` reason string."""
    match = _RPH_RE.search(str(act.reason or ""))
    if match is None:
        return 0.0
    digits = match.group(1).replace(",", "").replace("_", "")
    try:
        val = float(digits)
    except ValueError:
        return 0.0
    return val if val > 0.0 else 0.0


def is_low_horizon_starbase_sink(act: ActionPriorityLike) -> bool:
    """Return True for a Starbase sink `BUILD_SHIP` whose current shipyard queue is under half its horizon."""
    if str(act.kind or "").strip().upper() != "BUILD_SHIP":
        return False
    rsn = str(act.reason or "")
    rsn_l = rsn.lower()
    if "starbase sink" not in rsn_l and "starbase" not in str(act.target_name or "").lower():
        return False
    match = _STARBASE_SINK_QUEUE_RE.search(rsn)
    if match is None:
        return False
    try:
        cur_h = float(match.group(1))
        horizon_h = float(match.group(2))
    except ValueError:
        return False
    return horizon_h > 0.0 and cur_h < (0.5 * horizon_h)


def action_value_tier(
    act: ActionPriorityLike,
    *,
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
    recycle_floor_rph: float | None = None,
    state: object | None = None,
    allow_p1_recycle: bool = True,
    event_active: bool | None = None,
) -> int:
    """Classify an action into value tiers 0..5 (0=P0, 1=builder P1/emerg, 2=raid/pre-raid spy/starbase, 3=P1 filler, 4+=P2/P3)."""
    pr = _PRIO_RANK.get(str(act.priority or "").strip().upper(), 9)
    kind = str(act.kind or "").strip().upper()
    if pr == 0:
        return 0
    if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
        return 1
    if act.manual_queue_id is not None:
        return 1
    if pr == 1 and kind in _BUILDER_UNBLOCK_P1_KINDS:
        return 1
    if is_p1_promoted_recycle(
        act,
        state=state,
        recycle_floor_rph=recycle_floor_rph,
        allow_p1_recycle=allow_p1_recycle,
        event_active=event_active,
    ):
        return 1
    if kind == "ATTACK":
        return 2
    if is_pre_raid_safety_spy(act, waiting_raid_coords=waiting_raid_coords):
        return 2
    if kind == "BUILD_SHIP" and (
        coerce_int(act.planet_id, 0) in idle_shipyard_pids or is_low_horizon_starbase_sink(act)
    ):
        return 2
    if pr == 1:
        return 3
    if pr == 2:
        return 4
    return 5


def is_high_value_action(
    act: ActionPriorityLike,
    *,
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
) -> bool:
    """Return True for safety P0, builder-unblocking P1, ready raids, pre-raid safety spies, and idle-yard ships."""
    return (
        action_value_tier(
            act,
            idle_shipyard_pids=idle_shipyard_pids,
            waiting_raid_coords=waiting_raid_coords,
        )
        <= 2
    )


def _pos_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = coerce_finite_float(raw, -1.0)
    return val if val > 0.0 else None


def extract_yardstick_r_hi_floor(state_or_stats: object, planet_id: int | None = None) -> float | None:
    """Return high/low yardstick cutoff `R_hi` (`res/slot-h`) from `raid_stats`, or `None` when absent."""
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    if not isinstance(rs_obj, Mapping):
        return None
    hist = rs_obj.get("slot_yardstick_history")
    if isinstance(hist, Mapping):
        if planet_id is not None and isinstance(by_p := hist.get("by_planet"), Mapping):
            p_row = by_p.get(str(planet_id))
            if isinstance(p_row, Mapping):
                p_val = _pos_float(p_row.get("r_hi"))
                raw_cnt = p_row.get("r_hi_count")
                cnt_ok = raw_cnt is None or coerce_int(raw_cnt, 0) >= _YARDSTICK_MIN_HISTORY_ROWS
                if p_val is not None and cnt_ok:
                    return p_val
        emp = hist.get("empire")
        if isinstance(emp, Mapping) and (emp_val := _pos_float(emp.get("r_hi"))) is not None:
            return emp_val
    sy = rs_obj.get("slot_yardstick")
    if isinstance(sy, Mapping):
        if planet_id is not None and isinstance(cols := sy.get("colonies"), Mapping):
            c_row = cols.get(str(planet_id))
            if isinstance(c_row, Mapping) and (c_val := _pos_float(c_row.get("R_hi"))) is not None:
                return c_val
        emp_sy = sy.get("empire")
        if isinstance(emp_sy, Mapping) and (emp_sy_val := _pos_float(emp_sy.get("R_hi"))) is not None:
            return emp_sy_val
        if (top_val := _pos_float(sy.get("R_hi"))) is not None:
            return top_val
    return None


def is_high_value_recycle(act: ActionPriorityLike, *, rph_floor: float | None = None) -> bool:
    """Return True when ready `RECYCLE` clears the `rph_floor` yardstick and is not an event-bypass flight."""
    if str(act.kind or "").strip().upper() != "RECYCLE" or not bool(act.executable_now):
        return False
    if str(act.reason or "").startswith(RUBBLE_EVENT_PREFIX):
        return False
    if rph_floor is None or not math.isfinite(rph_floor) or rph_floor <= 0.0:
        return False
    return extract_attack_rph(act) >= float(rph_floor) - 1e-6


def is_rubble_event_week_active(state_or_stats: object | None) -> bool:
    """Return True when `raid_stats.event_calendar` indicates an active Rubblefields event week."""
    if state_or_stats is None:
        return False
    return bool(resolve_rubblefields_event_state(state_or_stats).get("event_active"))


def is_p1_promoted_recycle(
    act: ActionPriorityLike,
    *,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
    allow_p1_recycle: bool = True,
    event_active: bool | None = None,
) -> bool:
    """Return True when a ready non-prefix RECYCLE >= 2x ``R_hi`` shares P1 transport priority during event week."""
    if not allow_p1_recycle or str(act.kind or "").strip().upper() != "RECYCLE":
        return False
    ev_on = is_rubble_event_week_active(state) if event_active is None else bool(event_active)
    if not ev_on:
        return False
    r_hi = recycle_floor_rph if recycle_floor_rph is not None else extract_yardstick_r_hi_floor(state, act.planet_id)
    if r_hi is None or not math.isfinite(r_hi) or r_hi <= 0.0:
        return False
    return is_high_value_recycle(act, rph_floor=P1_RECYCLE_R_HI_MULTIPLIER * float(r_hi))


def _tier4_subrank(
    act: ActionPriorityLike,
    kind: str,
    *,
    recycle_floor_rph: float | None = None,
) -> tuple[int, float]:
    """Return tier-4 subrank placing ready high-yield RECYCLE (>= `recycle_floor_rph`) ahead of P2 fleet ops."""
    if kind == "MERCHANT_TRADE":
        return (-1, 0.0)
    if kind in _TIER4_ECON_KINDS:
        return (0, 0.0)
    if kind == "BUILD_SHIP":
        rsn_l = str(act.reason or "").lower()
        return (7 if rsn_l.startswith(("starbase program:", "starbase sink:")) else 0, 0.0)
    if is_high_value_recycle(act, rph_floor=recycle_floor_rph):
        return (1, -extract_attack_rph(act))
    if kind == "SPY":
        return (2, 0.0)
    if kind in ("COLONIZE", "ALIEN_PROBE"):
        return (3, 0.0)
    if kind == "TRANSPORT":
        return (4, 0.0)
    if kind == "STATION":
        return (5, 0.0)
    return (6, 0.0)


def ai_tick_rank_key(
    act: ActionPriorityLike,
    built_pids: set[int],
    idle_shipyard_pids: frozenset[int] = frozenset(),
    waiting_raid_coords: frozenset[str] = frozenset(),
    *,
    recycle_floor_rph: float | None = None,
    state: object | None = None,
    allow_p1_recycle: bool = True,
    event_active: bool | None = None,
) -> tuple[int, int, int, float, int]:
    """Deterministic value-first Commander sort key implementing `#532` pick order."""
    ev_on = is_rubble_event_week_active(state) if event_active is None else bool(event_active)
    tier = action_value_tier(
        act,
        idle_shipyard_pids=idle_shipyard_pids,
        waiting_raid_coords=waiting_raid_coords,
        recycle_floor_rph=recycle_floor_rph,
        state=state,
        allow_p1_recycle=allow_p1_recycle,
        event_active=ev_on,
    )
    kind = str(act.kind or "").strip().upper()
    is_manual = 0 if act.manual_queue_id is not None else 1
    if tier == 0:
        return (0, 0 if kind == "ALERT_HOSTILE" else (1 if kind == "ESCAPE_FLIGHT" else 2), 0, 0.0, 0)
    if tier == 1:
        if kind == "ESCAPE_FLIGHT":
            return (1, 0, -1, 0.0, 0)
        if kind == "RECALL_FLEET":
            return (1, 0, -1, 0.0, 1)
        if kind == "THROTTLE_BUILDING" and is_emergency_throttle_reason(act.reason):
            return (1, 0, 0, 0.0, 0)
        if kind == "ABANDON_COLONY":
            return (1, is_manual, 0, 0.0, 0)
        if kind == "SPECIALIZATION_SPEND":
            return (1, is_manual, 0, 0.0, 1)
        if kind in _PARALLEL_BUILD_KINDS:
            pid_v = coerce_int(act.planet_id, 0)
            return (1, is_manual, 1, 0.0, 1 if pid_v in built_pids else 0)
        if kind == "RESEARCH":
            return (1, is_manual, 1, 0.0, 1)
        if kind == "BUILD_SHIP":
            return (1, is_manual, 1, 0.0, 2)
        if kind == "MERCHANT_TRADE":
            return (1, is_manual, 2, 0.0, 0)
        if kind in ("TRANSPORT", "RECYCLE"):
            if ev_on:
                return (1, is_manual, 3, -extract_attack_rph(act), 0 if kind == "TRANSPORT" else 1)
            return (1, is_manual, 3, 0.0, 0)
        return (1, is_manual, 4, 0.0, 0)
    if tier == 2:
        if kind == "BUILD_SHIP" and (
            coerce_int(act.planet_id, 0) in idle_shipyard_pids or is_low_horizon_starbase_sink(act)
        ):
            return (2, 0, 0, 0.0, 0)
        if kind == "ATTACK":
            return (2, 1, 0, -extract_attack_rph(act), 0)
        return (2, 1, 1, 0.0, 0)
    if tier == 3:
        return (3, is_manual, 0, 0.0, 0)
    if tier == 4:
        eff_floor = (
            recycle_floor_rph
            if recycle_floor_rph is not None
            else (
                extract_yardstick_r_hi_floor(state, act.planet_id)
                if (state is not None and kind == "RECYCLE")
                else None
            )
        )
        sub, neg_rph = _tier4_subrank(act, kind, recycle_floor_rph=eff_floor)
        return (4, is_manual, sub, neg_rph, 0)
    return (5, is_manual, 0, 0.0, 0)


__all__ = [
    "ActionPriorityLike",
    "P1_RECYCLE_R_HI_MULTIPLIER",
    "P1_RECYCLE_STREAK_MAX",
    "action_value_tier",
    "ai_tick_rank_key",
    "collect_waiting_raid_coords",
    "extract_attack_rph",
    "extract_yardstick_r_hi_floor",
    "is_emergency_throttle_reason",
    "is_high_value_recycle",
    "is_high_value_action",
    "is_low_horizon_starbase_sink",
    "is_p1_promoted_recycle",
    "is_pre_raid_safety_spy",
    "is_rubble_event_week_active",
]
