"""Unified Blast furnace (`b2`) decision gate with precedence, hysteresis, and 60-minute cooldown."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass

from backend.core.model import PlanetState
from backend.planner.heuristics._common import _safe_strategy_float, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._types import (
    BLAST_FURNACE,
    METAL_OVERFLOW_RESUME_PCT,
    THROTTLE_COOLDOWN_SECONDS,
    PlannedAction,
)

_EMERGENCY_REASON_TOKENS: tuple[str, ...] = (
    "metal storage full",
    "negative energy",
    "pig iron is the bottleneck",
    "pig iron shortage",
    "waits for",
    "p0 ",
    "p1 ",
    "needs more metal on this colony",
    "metal needed for next priority",
    "p1-emergency",
)


@dataclass(frozen=True)
class FurnaceThrottleEvent:
    """Last live Blast furnace toggle recorded for a colony."""

    ts: float
    target_pct: int | None = None
    reason: str = ""
    emergency: bool | None = None


@dataclass(frozen=True)
class FurnaceDecision:
    """Canonical decision output for one colony's Blast furnace."""

    action: PlannedAction | None
    clear_overflow_flag: bool = False
    is_emergency: bool = False
    suppressed_by_cooldown: bool = False


def is_emergency_throttle_reason(reason: object) -> bool:
    """Return True when a recorded `THROTTLE_BUILDING` reason represents an emergency override."""
    txt = _safe_strategy_str(reason).strip().lower()
    if not txt:
        return False
    if "smelting for the hub" in txt or txt.startswith("ai-planner surplus:") or txt.startswith("ai-planner empire:"):
        return False
    return any(tok in txt for tok in _EMERGENCY_REASON_TOKENS)


def resolve_last_furnace_event(
    planet_id: int,
    *,
    cooldown_map: Mapping[int, float] | None,
    events_map: Mapping[int, object] | None,
    was_overflow_paused: bool,
) -> FurnaceThrottleEvent | None:
    """Merge `throttle_events[pid]` and `throttle_cooldowns[pid]` into one timestamped event."""
    raw_ev = events_map.get(planet_id) if events_map else None
    ev_ts: float | None = None
    ev_pct: int | None = None
    ev_reason = ""
    ev_emg: bool | None = None
    if isinstance(raw_ev, FurnaceThrottleEvent):
        ev_ts, ev_pct, ev_reason, ev_emg = raw_ev.ts, raw_ev.target_pct, raw_ev.reason, raw_ev.emergency
    elif isinstance(raw_ev, Mapping):
        ts_v = _safe_strategy_float(raw_ev.get("ts"), -1.0)
        if ts_v >= 0.0:
            ev_ts = ts_v
        raw_pct = raw_ev.get("target_pct", raw_ev.get("target_level"))
        if raw_pct is not None:
            ev_pct = max(0, min(100, _safe_strategy_int(raw_pct, 0)))
        ev_reason = _safe_strategy_str(raw_ev.get("reason"))
        if "emergency" in raw_ev and raw_ev["emergency"] is not None:
            ev_emg = bool(raw_ev["emergency"])

    cd_raw = cooldown_map.get(planet_id) if cooldown_map else None
    cd_ts = _safe_strategy_float(cd_raw, -1.0) if cd_raw is not None else -1.0
    if cd_ts >= 0.0 and (ev_ts is None or cd_ts > ev_ts):
        return FurnaceThrottleEvent(
            ts=cd_ts,
            target_pct=0 if was_overflow_paused else None,
            reason="",
            emergency=True if was_overflow_paused else None,
        )
    if ev_ts is None or ev_ts < 0.0:
        return None
    if ev_emg is None:
        ev_emg = was_overflow_paused or is_emergency_throttle_reason(ev_reason)
    return FurnaceThrottleEvent(ts=ev_ts, target_pct=ev_pct, reason=ev_reason, emergency=ev_emg)


def _throttle_action(planet: PlanetState, *, target_pct: int, priority: str, reason: str) -> PlannedAction:
    return PlannedAction(
        priority=priority,
        kind="THROTTLE_BUILDING",
        planet_id=planet.planet_id,
        planet_coords=_safe_strategy_str(planet.coords),
        target_id=BLAST_FURNACE,
        target_name=f"Blast furnace {target_pct}%",
        target_level=target_pct,
        reason=reason,
        executable_now=True,
    )


def _gate_with_cooldown(
    planet: PlanetState,
    *,
    want_target_pct: int,
    want_priority: str,
    want_reason: str,
    was_overflow_paused: bool,
    cur_b2_pct: int,
    last_ev: FurnaceThrottleEvent | None,
    in_cooldown: bool,
    p01_blocked_now_emergency: bool,
) -> FurnaceDecision:
    clear_flag = was_overflow_paused and cur_b2_pct > 0
    if in_cooldown:
        prior_was_emergency = True if (last_ev is None or last_ev.emergency is None) else bool(last_ev.emergency)
        if not (p01_blocked_now_emergency and not prior_was_emergency):
            return FurnaceDecision(action=None, clear_overflow_flag=clear_flag, suppressed_by_cooldown=True)
        return FurnaceDecision(
            action=_throttle_action(planet, target_pct=want_target_pct, priority="P1", reason=want_reason),
            clear_overflow_flag=clear_flag,
            is_emergency=True,
        )
    return FurnaceDecision(
        action=_throttle_action(planet, target_pct=want_target_pct, priority=want_priority, reason=want_reason),
        clear_overflow_flag=clear_flag,
        is_emergency=p01_blocked_now_emergency,
    )


def decide_planet_blast_furnace(
    planet: PlanetState,
    *,
    cur_b2_pct: int,
    want_target_pct: int | None,
    want_priority: str,
    want_reason: str | None,
    metal_full_with_pig_space: bool,
    metal_has_resume_space: bool,
    was_overflow_paused: bool,
    metal_cap_pct: float,
    bf_pig_used_full: float,
    ref_now: float,
    cooldown_map: Mapping[int, float] | None = None,
    events_map: Mapping[int, object] | None = None,
    negative_energy_emergency: bool = False,
    p01_blocked_now_emergency: bool = False,
    overflow_resume_reason: str | None = None,
) -> FurnaceDecision:
    """Canonical Blast furnace decision function shared by AI and heuristic controllers."""
    last_ev = resolve_last_furnace_event(
        planet.planet_id,
        cooldown_map=cooldown_map,
        events_map=events_map,
        was_overflow_paused=was_overflow_paused,
    )
    in_cooldown = last_ev is not None and (ref_now - last_ev.ts) < THROTTLE_COOLDOWN_SECONDS

    if metal_full_with_pig_space:
        if cur_b2_pct > 0:
            reason = (
                f"Metal storage full ({metal_cap_pct * 100:.0f}%) while Pig iron has free capacity — "
                f"pause Blast furnace ({cur_b2_pct}% -> 0%) until Metal drops below "
                f"{METAL_OVERFLOW_RESUME_PCT}% (saves +{bf_pig_used_full:.0f} Pig iron/h)"
            )
            return FurnaceDecision(
                action=_throttle_action(planet, target_pct=0, priority="P1", reason=reason), is_emergency=True
            )
        return FurnaceDecision(action=None)

    if negative_energy_emergency and cur_b2_pct > 0:
        msg = want_reason or "Negative energy balance: pause Blast furnace to 0%"
        return FurnaceDecision(
            action=_throttle_action(planet, target_pct=0, priority="P1", reason=msg), is_emergency=True
        )

    if was_overflow_paused and cur_b2_pct <= 0:
        if not metal_has_resume_space:
            return FurnaceDecision(action=None)
        if want_target_pct is None or want_target_pct <= 0:
            return FurnaceDecision(action=None, clear_overflow_flag=True)
        if in_cooldown:
            return FurnaceDecision(action=None, suppressed_by_cooldown=True)
        res_reason = overflow_resume_reason or (
            f"Metal overflow cleared ({metal_cap_pct * 100:.0f}% < {METAL_OVERFLOW_RESUME_PCT}%) — "
            f"auto-resume Blast furnace (0% -> {want_target_pct}%)"
        )
        return FurnaceDecision(
            action=_throttle_action(planet, target_pct=want_target_pct, priority="P1", reason=res_reason)
        )

    if want_target_pct is None or want_target_pct == cur_b2_pct or not want_reason:
        return FurnaceDecision(action=None, clear_overflow_flag=was_overflow_paused and cur_b2_pct > 0)

    return _gate_with_cooldown(
        planet,
        want_target_pct=want_target_pct,
        want_priority=want_priority,
        want_reason=want_reason,
        was_overflow_paused=was_overflow_paused,
        cur_b2_pct=cur_b2_pct,
        last_ev=last_ev,
        in_cooldown=in_cooldown,
        p01_blocked_now_emergency=p01_blocked_now_emergency,
    )


__all__ = [
    "FurnaceDecision",
    "FurnaceThrottleEvent",
    "decide_planet_blast_furnace",
    "is_emergency_throttle_reason",
    "resolve_last_furnace_event",
]
