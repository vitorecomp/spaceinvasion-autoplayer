"""Post-gate quiet probation policy, hostile-alert override resolution, and plan filtering (stdlib only)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
import datetime as dt
import math
import time

from backend.core.coercion import coerce_finite_float, coerce_int
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    effective_now_ts,
    is_attack_alert_active,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState, PlannedAction

DEFAULT_GATE_PROBATION_MINUTES: int = 45
MAX_GATE_PROBATION_MINUTES: int = 240
PROBATION_HOLD_MARKER: str = "[Hold: post-gate probation"

# P0 actions (handled by priority), escapes/recalls (incl. standing saves), and due research run as usual.
# Already-payable BUILD actions also run as usual (checked via missing.is_zero() + executable_now).
ALLOWED_PROBATION_KINDS: frozenset[str] = frozenset(
    {
        "ALERT_HOSTILE",
        "ESCAPE_FLIGHT",
        "RECALL_FLEET",
        "RESEARCH",
    }
)
_PASSIVE_ADVISORY_KINDS: frozenset[str] = frozenset({"WAIT_RESOURCES", "SHIP"})


@dataclass(frozen=True)
class GateProbationStatus:
    """Evaluated post-gate probation state for runtime guards, commander wakeups, and UI banners."""

    active: bool
    enabled: bool
    minutes: int
    cleared_ts: float | None
    until_ts: float | None
    until_hhmm_utc: str
    remaining_seconds: float
    elapsed_seconds: float | None
    label: str
    reason: str
    hostile_override_planet_ids: tuple[int, ...] = ()
    hostile_override_coords: tuple[str, ...] = ()

    def to_payload(self) -> dict[str, object]:
        """Serialize into a JSON-safe mapping for `/bot_status` and `/dashboard`."""
        return {
            "active": bool(self.active),
            "enabled": bool(self.enabled),
            "minutes": int(self.minutes),
            "cleared_ts": self.cleared_ts,
            "until_ts": self.until_ts,
            "until_hhmm_utc": self.until_hhmm_utc,
            "remaining_seconds": float(self.remaining_seconds),
            "elapsed_seconds": self.elapsed_seconds,
            "label": self.label,
            "reason": self.reason,
            "hostile_override_planet_ids": [int(pid) for pid in self.hostile_override_planet_ids],
        }


def resolve_seconds_since_gate_cleared(
    last_gate_cleared_ts: object,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Return non-negative elapsed seconds since the last gate clear, or `None` if never cleared."""
    cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    if cleared <= 0.0:
        return None
    eff_now = coerce_finite_float(now_ts, 0.0)
    if eff_now <= 0.0:
        eff_now = time.time()
    return round(max(0.0, eff_now - cleared), 1)


def _alert_check_now_ts(state: GameState, alert_arrival_ts: float, eff_now: float) -> float:
    st_val = coerce_finite_float(state.timestamp, 0.0)
    if (
        st_val > 0.0
        and abs(st_val - eff_now) > 300.0
        and alert_arrival_ts > 0.0
        and abs(alert_arrival_ts - st_val) < abs(alert_arrival_ts - eff_now)
    ):
        return st_val
    return eff_now


def resolve_open_hostile_override_planets(
    state: GameState | None,
    *,
    now_ts: float | None = None,
    actions: Sequence[PlannedAction] = (),
) -> tuple[frozenset[int], frozenset[str]]:
    """Return `(planet_ids, normalized_coords)` with open hostile attack alerts that override probation."""
    pids: set[int] = set()
    coords: set[str] = set()
    if isinstance(state, GameState):
        eff_now = coerce_finite_float(now_ts, 0.0)
        if eff_now <= 0.0:
            eff_now = effective_now_ts(state)
        hub_id = resolve_starbase_hub_planet_id(state)
        for alert in state.fleet_alerts or ():
            arr = coerce_finite_float(alert.arrival_ts, 0.0)
            check_now = _alert_check_now_ts(state, arr, eff_now)
            if not is_attack_alert_active(alert, now_ts=check_now):
                continue
            for planet in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id):
                if (pid := coerce_int(planet.planet_id, 0)) > 0:
                    pids.add(pid)
                if nc := normalize_coords(str(planet.coords or "")):
                    coords.add(nc)
            if nc_alert := normalize_coords(str(alert.target_coords or "")):
                coords.add(nc_alert)
    for act in actions:
        if str(act.kind or "").strip().upper() == "ALERT_HOSTILE":
            if (pid := coerce_int(act.planet_id, 0)) > 0:
                pids.add(pid)
            if nc := normalize_coords(str(act.planet_coords or "")):
                coords.add(nc)
    return frozenset(pids), frozenset(coords)


def _format_utc_hhmm(ts: float) -> str:
    return dt.datetime.fromtimestamp(float(ts), tz=dt.timezone.utc).strftime("%H:%M")


def compute_gate_probation_status(
    last_gate_cleared_ts: object,
    probation_minutes: object,
    *,
    now_ts: float | None = None,
    state: GameState | None = None,
    actions: Sequence[PlannedAction] = (),
    captcha_blocked: bool = False,
    login_blocked: bool = False,
) -> GateProbationStatus:
    """Compute active window, HH:MM UTC deadline, rationale, and hostile-alert overrides for post-gate probation."""
    minutes = max(0, min(MAX_GATE_PROBATION_MINUTES, coerce_int(probation_minutes, DEFAULT_GATE_PROBATION_MINUTES)))
    enabled = minutes > 0
    raw_cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    cleared: float | None = round(raw_cleared, 3) if raw_cleared > 0.0 else None
    eff_now = coerce_finite_float(now_ts, 0.0)
    if eff_now <= 0.0:
        eff_now = time.time()

    elapsed: float | None = None
    until_ts: float | None = None
    until_hhmm = ""
    remaining = 0.0
    active = False

    if cleared is not None:
        raw_elapsed = eff_now - cleared
        elapsed = round(max(0.0, raw_elapsed), 1)
        if enabled:
            duration_s = float(minutes) * 60.0
            until_ts = round(cleared + duration_s, 3)
            until_hhmm = _format_utc_hhmm(until_ts)
            if not captcha_blocked and not login_blocked and raw_elapsed >= -1.0 and raw_elapsed < duration_s:
                active = True
                remaining = round(max(0.0, until_ts - eff_now), 1)

    ov_pids, ov_coords = resolve_open_hostile_override_planets(state, now_ts=eff_now, actions=actions)
    if not active:
        return GateProbationStatus(
            active=False,
            enabled=enabled,
            minutes=minutes,
            cleared_ts=cleared,
            until_ts=until_ts,
            until_hhmm_utc=until_hhmm,
            remaining_seconds=0.0,
            elapsed_seconds=elapsed,
            label="",
            reason="",
            hostile_override_planet_ids=tuple(sorted(ov_pids)),
            hostile_override_coords=tuple(sorted(ov_coords)),
        )

    rem_min = max(1, math.ceil(remaining / 60.0))
    label = f"probation until {until_hhmm}"
    reason = (
        f"Post-gate probation for {minutes}m after gate clear ({rem_min}m remaining): "
        "P0 escapes/recalls, standing saves, due research, and already-payable builds run as usual; "
        "optional sweeps, spies, raids, harvests, transports, loans, convoys, furnace throttles, and message hygiene wait."
    )
    if ov_pids:
        ov_str = ", ".join(str(pid) for pid in sorted(ov_pids))
        reason = f"{reason} Overridden for planet(s) {ov_str} by open hostile alert."

    return GateProbationStatus(
        active=True,
        enabled=enabled,
        minutes=minutes,
        cleared_ts=cleared,
        until_ts=until_ts,
        until_hhmm_utc=until_hhmm,
        remaining_seconds=remaining,
        elapsed_seconds=elapsed,
        label=label,
        reason=reason,
        hostile_override_planet_ids=tuple(sorted(ov_pids)),
        hostile_override_coords=tuple(sorted(ov_coords)),
    )


def is_action_hostile_probation_overridden(
    act: PlannedAction,
    status: GateProbationStatus,
) -> bool:
    """Return True when an open hostile alert overrides probation for `act`'s target planet."""
    pid = coerce_int(act.planet_id, 0)
    if pid > 0 and pid in status.hostile_override_planet_ids:
        return True
    nc = normalize_coords(str(act.planet_coords or ""))
    return bool(nc and nc in status.hostile_override_coords)


def is_action_allowed_during_gate_probation(
    act: PlannedAction,
    status: GateProbationStatus,
) -> bool:
    """Return True when `act` should run normally despite an active post-gate probation window."""
    if not status.active:
        return True
    prio = str(act.priority or "").strip().upper()
    kind = str(act.kind or "").strip().upper()
    if prio == "P0" or kind in ALLOWED_PROBATION_KINDS:
        return True
    if kind == "BUILD":
        return bool(act.executable_now) and act.missing.is_zero()
    return is_action_hostile_probation_overridden(act, status)


def _hold_action_for_probation(act: PlannedAction, until_hhmm_utc: str) -> PlannedAction:
    tag = f"{PROBATION_HOLD_MARKER} until {until_hhmm_utc} UTC]"
    base_reason = str(act.reason or "").strip()
    new_reason = (
        base_reason
        if PROBATION_HOLD_MARKER in base_reason
        else (f"{base_reason} {tag}".strip() if base_reason else tag)
    )
    return replace(
        act,
        executable_now=False,
        wait_seconds=None,
        reason=new_reason,
    )


def filter_actions_for_gate_probation(
    actions: Sequence[PlannedAction],
    status: GateProbationStatus,
) -> list[PlannedAction]:
    """Defer optional planned actions while keeping P0/recalls/saves/due research/payable builds/hostile overrides runnable."""
    if not status.active or not actions:
        return list(actions)
    kept: list[PlannedAction] = []
    held: list[PlannedAction] = []
    for act in actions:
        kind = str(act.kind or "").strip().upper()
        if is_action_allowed_during_gate_probation(act, status):
            kept.append(act)
            continue
        if not bool(act.executable_now) and kind in _PASSIVE_ADVISORY_KINDS:
            kept.append(act)
            continue
        if not bool(act.executable_now) and kind == "BUILD":
            kept.append(act)
            continue
        held.append(_hold_action_for_probation(act, status.until_hhmm_utc or "UTC"))
    return [*kept, *held]


def apply_tick_gate_probation(
    state: object,
    probation_minutes: object,
    actions: Sequence[PlannedAction],
    *,
    last_gate_cleared_ts: object,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Filter Commander tick `actions` using `last_gate_cleared_ts` and `probation_minutes`."""
    cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    mins = coerce_int(probation_minutes, DEFAULT_GATE_PROBATION_MINUTES)
    if cleared <= 0.0 or mins <= 0:
        return list(actions)
    eff_state = state if isinstance(state, GameState) else None
    status = compute_gate_probation_status(cleared, mins, now_ts=now_ts, state=eff_state, actions=actions)
    return filter_actions_for_gate_probation(actions, status)


def parse_bot_ctrl_probation_fields(
    bot_ctrl: Mapping[str, object],
) -> tuple[float | None, float | None, dict[str, object] | None]:
    """Extract `(last_gate_cleared_ts, seconds_since_gate_cleared, gate_probation)` from `/bot_status`."""
    raw_gp = bot_ctrl.get("gate_probation")
    gate_probation = {str(k): v for k, v in raw_gp.items()} if isinstance(raw_gp, Mapping) else None
    cleared_ts = coerce_finite_float(bot_ctrl.get("last_gate_cleared_ts"), 0.0)
    sec_raw = bot_ctrl.get("seconds_since_gate_cleared")
    sec_val: float | None = None
    if isinstance(sec_raw, (int, float)) and not isinstance(sec_raw, bool) and math.isfinite(float(sec_raw)):
        sec_val = max(0.0, float(sec_raw))
    return (cleared_ts if cleared_ts > 0.0 else None), sec_val, gate_probation


def resolve_snapshot_cleared_ts(
    last_gate_cleared_ts: float | None,
    seconds_since_gate_cleared: float | None,
    gate_probation: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Resolve `last_gate_cleared_ts` from snapshot fields or `seconds_since_gate_cleared`."""
    if last_gate_cleared_ts is not None and last_gate_cleared_ts > 0.0:
        return last_gate_cleared_ts
    if isinstance(gate_probation, Mapping):
        gp_ts = coerce_finite_float(gate_probation.get("cleared_ts"), 0.0)
        if gp_ts > 0.0:
            return gp_ts
    if seconds_since_gate_cleared is not None and seconds_since_gate_cleared >= 0.0:
        eff_now = coerce_finite_float(now_ts, 0.0) or time.time()
        return max(0.0, eff_now - seconds_since_gate_cleared)
    return None


def is_coords_hostile_probation_overridden(
    state: object,
    planet_id: object,
    planet_coords: object,
) -> bool:
    """Return True when an open hostile alert in `state` targets `(planet_id, planet_coords)`."""
    if not isinstance(state, GameState):
        return False
    ov_pids, ov_coords = resolve_open_hostile_override_planets(state)
    if (pid := coerce_int(planet_id, 0)) > 0 and pid in ov_pids:
        return True
    nc = normalize_coords(str(planet_coords or ""))
    return bool(nc and nc in ov_coords)


__all__ = [
    "ALLOWED_PROBATION_KINDS",
    "DEFAULT_GATE_PROBATION_MINUTES",
    "GateProbationStatus",
    "MAX_GATE_PROBATION_MINUTES",
    "PROBATION_HOLD_MARKER",
    "apply_tick_gate_probation",
    "compute_gate_probation_status",
    "filter_actions_for_gate_probation",
    "is_action_allowed_during_gate_probation",
    "is_action_hostile_probation_overridden",
    "is_coords_hostile_probation_overridden",
    "parse_bot_ctrl_probation_fields",
    "resolve_open_hostile_override_planets",
    "resolve_seconds_since_gate_cleared",
    "resolve_snapshot_cleared_ts",
]
