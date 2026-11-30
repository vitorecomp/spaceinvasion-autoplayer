"""Hub slot-hour pricing and unified ATTACK/RECYCLE/STATION value ranking (stdlib only).

Empirical Hub baseline inputs from live 24h/72h telemetry:
- `#1293`: 31/43 samples (~72.1%) had Hub slots held at the escape-reserve cap (13/14 in flight).
- `#1297`: 302/390 snapshots (~77.4%) had two concurrent Hub standing saves consuming Hub slots.
"""

from __future__ import annotations

from collections.abc import Mapping
import math
import re
from typing import Protocol, cast

from backend.core._hostile_slots import hub_has_permanent_escape_reserve
from backend.core._model_types import GameState, PlanetState
from backend.core.catch_up_value import hub_convoy_cost_rph, value_per_browser_second
from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.hub_drain import is_hub_surplus_recycler_station, resolve_hub_planet

HUB_SLOT_CONGESTION_PROB: float = 31.0 / 43.0
HUB_DUAL_STANDING_SAVE_PROB: float = 302.0 / 390.0
HUB_DEFAULT_CYCLE_HOURS: float = 2.0
HUB_CONGESTED_FREE_SLOTS_MAX: int = 3
_YARDSTICK_MIN_HISTORY_ROWS: int = 5
_RPH_RE = re.compile(r"([0-9][0-9,\._]*)\s*res/h\b", re.IGNORECASE | re.ASCII)
_DURATION_TAG_RE = re.compile(
    r"(?:(\d+)d\s*)?(?:(\d+)h\s*)?(?:(\d+)m\s*)?(?:(\d+)s\s*)?(?:RT|one-way)\b",
    re.IGNORECASE | re.ASCII,
)
_P2_RPH_CAP: int = 1_000_000_000


class ActionValueLike(Protocol):
    """Minimal structural surface for slot-hour pricing and value ranking."""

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
    def executable_now(self) -> bool: ...


def _pos_float(raw: object) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    val = coerce_finite_float(raw, -1.0)
    return val if val > 0.0 else None


def extract_attack_rph(act: ActionValueLike) -> float:
    """Parse expected loot/harvest per round-trip hour (`res/h`) from an action reason string."""
    match = _RPH_RE.search(str(getattr(act, "reason", act) or ""))
    if match is None:
        return 0.0
    digits = match.group(1).replace(",", "").replace("_", "")
    try:
        val = float(digits)
    except ValueError:
        return 0.0
    return val if val > 0.0 else 0.0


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


def extract_yardstick_h_hi(state_or_stats: object, planet_id: int | None = None) -> float | None:
    """Return high-value mean round-trip duration `H_hi` (hours) from `raid_stats`, or `None`."""
    rs_obj = getattr(state_or_stats, "raid_stats", state_or_stats)
    if not isinstance(rs_obj, Mapping):
        return None
    hist = rs_obj.get("slot_yardstick_history")
    if isinstance(hist, Mapping):
        if planet_id is not None and isinstance(by_p := hist.get("by_planet"), Mapping):
            p_row = by_p.get(str(planet_id))
            if isinstance(p_row, Mapping):
                p_val = _pos_float(p_row.get("hi_mean_rt_h"))
                raw_cnt = p_row.get("hi_rt_count")
                if p_val is not None and (raw_cnt is None or coerce_int(raw_cnt, 0) >= _YARDSTICK_MIN_HISTORY_ROWS):
                    return p_val
        emp = hist.get("empire")
        if isinstance(emp, Mapping) and (emp_val := _pos_float(emp.get("hi_mean_rt_h"))) is not None:
            return emp_val
    sy = rs_obj.get("slot_yardstick")
    if isinstance(sy, Mapping):
        if planet_id is not None and isinstance(cols := sy.get("colonies"), Mapping):
            c_row = cols.get(str(planet_id))
            if isinstance(c_row, Mapping) and (c_val := _pos_float(c_row.get("H_hi"))) is not None:
                return c_val
        emp_sy = sy.get("empire")
        if isinstance(emp_sy, Mapping) and (emp_sy_val := _pos_float(emp_sy.get("H_hi"))) is not None:
            return emp_sy_val
        if (top_val := _pos_float(sy.get("H_hi"))) is not None:
            return top_val
    return None


def is_high_value_recycle(act: ActionValueLike, *, rph_floor: float | None = None) -> bool:
    """Return True when ready `RECYCLE` clears `rph_floor` and is not an event-bypass flight."""
    if str(act.kind or "").strip().upper() != "RECYCLE" or not bool(act.executable_now):
        return False
    if str(act.reason or "").startswith(RUBBLE_EVENT_PREFIX):
        return False
    if rph_floor is None or not math.isfinite(rph_floor) or rph_floor <= 0.0:
        return False
    return extract_attack_rph(act) >= float(rph_floor) - 1e-6


def extract_action_duration_hours(act: object) -> float | None:
    """Parse flight slot-hold duration in hours (`RT` or `one-way`) from an action or reason string."""
    dur_s = getattr(act, "duration_seconds", None)
    if isinstance(dur_s, (int, float)) and not isinstance(dur_s, bool) and math.isfinite(dur_s) and dur_s > 0.0:
        return float(dur_s) / 3600.0
    reason = str(getattr(act, "reason", act) or "")
    match = _DURATION_TAG_RE.search(reason)
    if match is None or not any(match.group(i) for i in (1, 2, 3, 4)):
        return None
    seconds = (
        coerce_int(match.group(1) or 0, 0) * 86_400
        + coerce_int(match.group(2) or 0, 0) * 3_600
        + coerce_int(match.group(3) or 0, 0) * 60
        + coerce_int(match.group(4) or 0, 0)
    )
    return float(seconds) / 3_600.0 if seconds > 0 else None


def is_hub_slot_pricing_active(state: object | None, planet_id: int) -> bool:
    """Return True when `planet_id` is the permanent starbase Hub subject to slot-hour pricing."""
    if state is None or planet_id <= 0:
        return False
    hub = resolve_hub_planet(state)
    if hub is None:
        return False
    hub_pid = coerce_int(getattr(hub, "planet_id", 0), 0)
    if hub_pid <= 0 or int(planet_id) != hub_pid:
        return False
    return bool(hub_has_permanent_escape_reserve(cast(GameState | None, state), cast(PlanetState | None, hub)))


def hub_slot_lock_multiplier(state: object | None, planet_id: int, duration_h: float | None) -> float:
    """Return Hub slot-hour congestion lock multiplier (`>= 1.0`) penalizing holds longer than 1 cycle."""
    if duration_h is None or not math.isfinite(duration_h) or duration_h <= 0.0:
        return 1.0
    if not is_hub_slot_pricing_active(state, planet_id):
        return 1.0
    h_hi = extract_yardstick_h_hi(state, planet_id)
    h_ref = max(HUB_DEFAULT_CYCLE_HOURS, h_hi if h_hi is not None else HUB_DEFAULT_CYCLE_HOURS)
    if duration_h <= h_ref:
        return 1.0
    excess_cycles = (duration_h - h_ref) / h_ref
    return 1.0 + HUB_SLOT_CONGESTION_PROB * HUB_DUAL_STANDING_SAVE_PROB * excess_cycles


def priced_slot_rph(
    gross_rph: float,
    *,
    state: object | None = None,
    planet_id: int = 0,
    duration_h: float | None = None,
) -> float:
    """Return slot-hour-priced `res/h` (`gross_rph / lock_multiplier` on congested Hub, else `gross_rph`)."""
    val = coerce_finite_float(gross_rph, 0.0)
    if val <= 0.0:
        return 0.0
    mult = hub_slot_lock_multiplier(state, planet_id, duration_h)
    return val / max(1.0, mult)


def priced_action_rph(act: ActionValueLike, *, state: object | None = None) -> float:
    """Return Hub-slot-hour-priced `res/h` for `ATTACK`, `RECYCLE`, `STATION`, or `Hub convoy:` `TRANSPORT`."""
    dur_h = extract_action_duration_hours(act)
    gross = extract_attack_rph(act) or hub_convoy_cost_rph(act, dur_h)
    if gross <= 0.0:
        return 0.0
    return priced_slot_rph(gross, state=state, planet_id=coerce_int(act.planet_id, 0), duration_h=dur_h)


def hub_slot_shadow_rph(
    state: object | None,
    planet_id: int,
    *,
    rph_floor: float | None = None,
) -> float:
    """Return Hub slot-hour shadow price (`p_cong * R_hi`) when Hub pricing and `R_hi` are active."""
    if not is_hub_slot_pricing_active(state, planet_id):
        return 0.0
    eff = rph_floor if rph_floor is not None else extract_yardstick_r_hi_floor(state, planet_id)
    if eff is None or not math.isfinite(eff) or eff <= 0.0:
        return 0.0
    return HUB_SLOT_CONGESTION_PROB * float(eff)


def is_hub_slot_cost_held(
    state: object | None,
    planet_id: int,
    *,
    gross_rph: float,
    duration_h: float,
    free_usable_slots: int,
    rph_floor: float | None = None,
) -> tuple[bool, float, float]:
    """Return `(held, priced_rph, shadow_rph)` when a long Hub flight destroys net slot-hour value."""
    p_rph = priced_slot_rph(gross_rph, state=state, planet_id=planet_id, duration_h=duration_h)
    shadow = hub_slot_shadow_rph(state, planet_id, rph_floor=rph_floor)
    if shadow <= 0.0 or free_usable_slots > HUB_CONGESTED_FREE_SLOTS_MAX:
        return False, p_rph, shadow
    return bool(p_rph < shadow - 1e-6), p_rph, shadow


def is_high_value_station(
    act: ActionValueLike,
    *,
    state: object | None = None,
    rph_floor: float | None = None,
) -> bool:
    """Return True when ready `P2 STATION` carries priced yield >= `rph_floor`."""
    if str(act.kind or "").strip().upper() != "STATION" or not bool(act.executable_now):
        return False
    if is_hub_surplus_recycler_station(act):
        return False
    eff = (
        rph_floor
        if rph_floor is not None
        else (extract_yardstick_r_hi_floor(state, act.planet_id) if state is not None else None)
    )
    if eff is None or not math.isfinite(eff) or eff <= 0.0:
        return False
    return priced_action_rph(act, state=state) >= float(eff) - 1e-6


def is_ranked_discovery_spy(act: ActionValueLike) -> bool:
    """Return True when ready `SPY` is a first-seen raid discovery scout with a positive EV rate."""
    if str(act.kind or "").strip().upper() != "SPY" or not bool(act.executable_now):
        return False
    if "(free slot)" in str(act.target_name or "").strip().lower():
        return False
    reason_l = str(act.reason or "").lower()
    if (
        not reason_l
        or "[hold:" in reason_l
        or "stale" in reason_l
        or "colony" in reason_l
        or "verify" in reason_l
        or "safety" in reason_l
    ):
        return False
    return extract_attack_rph(act) > 0.0


def is_high_value_hub_convoy(act: ActionValueLike, *, state: object | None = None) -> bool:
    """Return True when ready `P2 TRANSPORT` is a valued `Hub convoy:` (or carries priced `res/h`)."""
    if str(act.kind or "").strip().upper() != "TRANSPORT" or not bool(act.executable_now):
        return False
    reason_s = str(act.reason or "")
    if not reason_s.startswith("Hub convoy:") and extract_attack_rph(act) <= 0.0:
        return False
    return priced_action_rph(act, state=state) > 0.0


def unified_high_value_fleet_rph(
    act: ActionValueLike,
    *,
    state: object | None = None,
    rph_floor: float | None = None,
    require_floor_for_attack: bool = False,
    require_floor_for_recycle_and_station: bool = True,
) -> float | None:
    """Return Hub-priced `res/slot-h` if `act` belongs in the unified `ATTACK`/`RECYCLE`/`STATION`/`TRANSPORT` band."""
    if not bool(act.executable_now):
        return None
    kind = str(act.kind or "").strip().upper()
    pid = coerce_int(act.planet_id, 0)
    eff_floor = (
        rph_floor
        if rph_floor is not None
        else (extract_yardstick_r_hi_floor(state, pid) if state is not None else None)
    )
    if kind == "RECYCLE":
        if require_floor_for_recycle_and_station or eff_floor is not None:
            if not is_high_value_recycle(act, rph_floor=eff_floor):
                return None
        elif str(act.reason or "").startswith(RUBBLE_EVENT_PREFIX):
            return None
        p_rph = priced_action_rph(act, state=state)
        return p_rph if p_rph > 0.0 else None
    if kind == "STATION":
        if require_floor_for_recycle_and_station or eff_floor is not None:
            if not is_high_value_station(act, state=state, rph_floor=eff_floor):
                return None
        elif is_hub_surplus_recycler_station(act):
            return None
        p_rph = priced_action_rph(act, state=state)
        return p_rph if p_rph > 0.0 else None
    if kind == "TRANSPORT":
        return priced_action_rph(act, state=state) if is_high_value_hub_convoy(act, state=state) else None
    if kind == "SPY":
        if not is_ranked_discovery_spy(act):
            return None
        p_rph = extract_attack_rph(act)
        return p_rph if p_rph > 0.0 else None
    if kind == "ATTACK":
        if require_floor_for_attack and (eff_floor is None or eff_floor <= 0.0):
            return None
        p_rph = priced_action_rph(act, state=state)
        if eff_floor is not None and eff_floor > 0.0 and is_hub_slot_pricing_active(state, pid):
            if p_rph < float(eff_floor) - 1e-6:
                return None
        return p_rph
    return None


def compute_station_slot_rph(
    *,
    deployed_s11: int,
    one_way_seconds: float,
    per_rec_cap: int,
    state: object | None = None,
    donor_planet_id: int = 0,
) -> float:
    """Return Hub-priced resources unlocked per donor slot-hour for a one-way `s11 STATION` flight."""
    if deployed_s11 <= 0 or per_rec_cap <= 0 or one_way_seconds <= 0.0:
        return 0.0
    ow_h = max(1.0 / 3_600.0, float(one_way_seconds) / 3_600.0)
    gross = float(deployed_s11 * per_rec_cap) / ow_h
    return priced_slot_rph(gross, state=state, planet_id=donor_planet_id, duration_h=ow_h)


def p2_value_sort_key(
    act: ActionValueLike,
    *,
    state: object | None = None,
    recycle_floor_rph: float | None = None,
    require_floor_for_attack: bool = True,
) -> tuple[int, int] | None:
    """Return `(1, -scaled_value_per_browser_s)` for unified `ATTACK`/`RECYCLE`/`STATION`/`TRANSPORT` ordering."""
    val_rph = unified_high_value_fleet_rph(
        act,
        state=state,
        rph_floor=recycle_floor_rph,
        require_floor_for_attack=require_floor_for_attack,
    )
    if val_rph is None:
        return None
    val_per_bs = value_per_browser_second(val_rph, act.kind, state=state)
    return (1, -min(_P2_RPH_CAP, max(1, round(val_per_bs * 1_000.0))))


__all__ = [
    "ActionValueLike",
    "HUB_CONGESTED_FREE_SLOTS_MAX",
    "HUB_DEFAULT_CYCLE_HOURS",
    "HUB_DUAL_STANDING_SAVE_PROB",
    "HUB_SLOT_CONGESTION_PROB",
    "compute_station_slot_rph",
    "extract_action_duration_hours",
    "extract_attack_rph",
    "extract_yardstick_h_hi",
    "extract_yardstick_r_hi_floor",
    "hub_slot_lock_multiplier",
    "hub_slot_shadow_rph",
    "is_high_value_hub_convoy",
    "is_high_value_recycle",
    "is_high_value_station",
    "is_hub_slot_cost_held",
    "is_hub_slot_pricing_active",
    "is_ranked_discovery_spy",
    "p2_value_sort_key",
    "priced_action_rph",
    "priced_slot_rph",
    "unified_high_value_fleet_rph",
]
