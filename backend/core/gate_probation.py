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
DEFAULT_BOOT_PROBATION_MINUTES: int = 10
MAX_BOOT_PROBATION_MINUTES: int = 120
PROBATION_HOLD_MARKER: str = "[Hold: post-gate probation"
BOOT_PROBATION_HOLD_MARKER: str = "[Hold: post-boot probation"

# P0 actions (handled by priority), escapes/recalls (incl. standing saves), and due research run as usual.
# Already-payable BUILD and BUILD_SHIP actions also run as usual (checked via missing.is_zero() + executable_now).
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
    gate_active: bool = False
    boot_active: bool = False
    boot_minutes: int = DEFAULT_BOOT_PROBATION_MINUTES
    boot_ts: float | None = None
    boot_until_ts: float | None = None
    seconds_since_api_boot: float | None = None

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
            "gate_active": bool(self.gate_active),
            "boot_active": bool(self.boot_active),
            "boot_minutes": int(self.boot_minutes),
            "boot_ts": self.boot_ts,
            "boot_until_ts": self.boot_until_ts,
            "seconds_since_api_boot": self.seconds_since_api_boot,
        }


def resolve_seconds_since_api_boot(
    api_boot_ts: object,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Return non-negative elapsed seconds since `api_boot`, or `None` if unknown."""
    boot = coerce_finite_float(api_boot_ts, 0.0)
    if boot <= 0.0:
        return None
    eff_now = coerce_finite_float(now_ts, 0.0)
    if eff_now <= 0.0:
        eff_now = time.time()
    if eff_now < boot - 1.0:
        return None
    return round(max(0.0, eff_now - boot), 1)


def has_probation_hold_marker(reason: object) -> bool:
    """Return True when `reason` carries either a post-gate or post-boot probation hold tag."""
    txt = str(reason or "")
    return PROBATION_HOLD_MARKER in txt or BOOT_PROBATION_HOLD_MARKER in txt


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


def _eval_probation_window(
    start_ts: float | None,
    minutes: int,
    *,
    eff_now: float,
    blocked: bool,
) -> tuple[bool, float | None, float | None]:
    if start_ts is None:
        return False, None, None
    raw_elapsed = eff_now - start_ts
    elapsed = round(max(0.0, raw_elapsed), 1)
    if minutes <= 0:
        return False, None, elapsed
    duration_s = float(minutes) * 60.0
    until_ts = round(start_ts + duration_s, 3)
    active = (not blocked) and raw_elapsed >= -1.0 and raw_elapsed < duration_s
    return active, until_ts, elapsed


def compute_gate_probation_status(
    last_gate_cleared_ts: object,
    probation_minutes: object,
    *,
    now_ts: float | None = None,
    state: GameState | None = None,
    actions: Sequence[PlannedAction] = (),
    captcha_blocked: bool = False,
    login_blocked: bool = False,
    api_boot_ts: object = None,
    boot_probation_minutes: object = DEFAULT_BOOT_PROBATION_MINUTES,
    full_boost: bool = False,
) -> GateProbationStatus:
    """Evaluate active post-gate + 10m post-`api_boot` probation window, deadline, and alert overrides."""
    minutes = max(0, min(MAX_GATE_PROBATION_MINUTES, coerce_int(probation_minutes, DEFAULT_GATE_PROBATION_MINUTES)))
    boot_minutes = max(
        0, min(MAX_BOOT_PROBATION_MINUTES, coerce_int(boot_probation_minutes, DEFAULT_BOOT_PROBATION_MINUTES))
    )
    enabled = minutes > 0
    raw_cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    cleared: float | None = round(raw_cleared, 3) if raw_cleared > 0.0 else None
    raw_boot = coerce_finite_float(api_boot_ts, 0.0)
    boot_ts: float | None = round(raw_boot, 3) if raw_boot > 0.0 else None
    eff_now = coerce_finite_float(now_ts, 0.0) or time.time()
    blocked = bool(captcha_blocked or login_blocked)

    gate_active, gate_until, elapsed = _eval_probation_window(cleared, minutes, eff_now=eff_now, blocked=blocked)
    boot_active, boot_until, _ = _eval_probation_window(boot_ts, boot_minutes, eff_now=eff_now, blocked=blocked)
    boot_elapsed = resolve_seconds_since_api_boot(boot_ts, now_ts=eff_now)

    if full_boost:
        gate_active = False
        boot_active = False
    active = gate_active or boot_active
    active_deadlines = [
        ts for on, ts in ((gate_active, gate_until), (boot_active, boot_until)) if on and ts is not None
    ]
    until_ts: float | None = (
        max(active_deadlines) if active_deadlines else (gate_until if gate_until is not None else boot_until)
    )
    until_hhmm = _format_utc_hhmm(until_ts) if until_ts is not None else ""
    remaining = round(max(0.0, until_ts - eff_now), 1) if (active and until_ts is not None) else 0.0

    ov_pids, ov_coords = resolve_open_hostile_override_planets(state, now_ts=eff_now, actions=actions)
    label, reason = "", ""
    if active:
        rem_min = max(1, math.ceil(remaining / 60.0))
        label = (
            f"boot probation until {until_hhmm}"
            if (boot_active and not gate_active)
            else f"probation until {until_hhmm}"
        )
        if gate_active and boot_active:
            src_desc = f"Post-gate ({minutes}m) + post-boot ({boot_minutes}m) probation ({rem_min}m remaining):"
        elif gate_active:
            src_desc = f"Post-gate probation for {minutes}m after gate clear ({rem_min}m remaining):"
        else:
            src_desc = f"Post-boot probation for {boot_minutes}m after api_boot ({rem_min}m remaining):"
        reason = (
            f"{src_desc} "
            "P0 escapes/recalls, standing saves, due research, and already-payable builds run as usual; "
            "no SPY, no optional fleet-page opens, sweeps, furnace throttles, or message hygiene (paced state reads)."
        )
        if ov_pids:
            reason = (
                f"{reason} Overridden for planet(s) {', '.join(str(p) for p in sorted(ov_pids))} by open hostile alert."
            )

    return GateProbationStatus(
        active=active,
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
        gate_active=gate_active,
        boot_active=boot_active,
        boot_minutes=boot_minutes,
        boot_ts=boot_ts,
        boot_until_ts=boot_until,
        seconds_since_api_boot=boot_elapsed,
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
    """Return True when `act` should run normally despite an active post-gate or post-boot probation window."""
    if not status.active:
        return True
    prio = str(act.priority or "").strip().upper()
    kind = str(act.kind or "").strip().upper()
    if prio == "P0" or kind in ALLOWED_PROBATION_KINDS:
        return True
    if kind == "SPY":
        return False
    if kind in ("BUILD", "BUILD_SHIP"):
        return bool(act.executable_now) and act.missing.is_zero()
    return is_action_hostile_probation_overridden(act, status)


def _hold_action_for_probation(
    act: PlannedAction,
    until_hhmm_utc: str,
    *,
    marker: str = PROBATION_HOLD_MARKER,
) -> PlannedAction:
    tag = f"{marker} until {until_hhmm_utc} UTC]"
    base_reason = str(act.reason or "").strip()
    new_reason = (
        base_reason
        if has_probation_hold_marker(base_reason)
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
    """Defer optional planned actions while keeping P0/recalls/saves/due research/payable builds & ships runnable."""
    if not status.active or not actions:
        return list(actions)
    kept: list[PlannedAction] = []
    held: list[PlannedAction] = []
    hold_marker = PROBATION_HOLD_MARKER if status.gate_active or not status.boot_active else BOOT_PROBATION_HOLD_MARKER
    for act in actions:
        kind = str(act.kind or "").strip().upper()
        if is_action_allowed_during_gate_probation(act, status):
            kept.append(act)
            continue
        if not bool(act.executable_now) and kind in _PASSIVE_ADVISORY_KINDS:
            kept.append(act)
            continue
        if not bool(act.executable_now) and kind in ("BUILD", "BUILD_SHIP"):
            kept.append(act)
            continue
        held.append(_hold_action_for_probation(act, status.until_hhmm_utc or "UTC", marker=hold_marker))
    return [*kept, *held]


def apply_tick_gate_probation(
    state: object,
    probation_minutes: object,
    actions: Sequence[PlannedAction],
    *,
    last_gate_cleared_ts: object,
    api_boot_ts: object = None,
    boot_probation_minutes: object = DEFAULT_BOOT_PROBATION_MINUTES,
    now_ts: float | None = None,
    full_boost: bool = False,
) -> list[PlannedAction]:
    """Filter Commander tick `actions` using post-gate + 10m post-`api_boot` probation windows."""
    if full_boost:
        return list(actions)
    cleared = coerce_finite_float(last_gate_cleared_ts, 0.0)
    boot_ts = coerce_finite_float(api_boot_ts, 0.0)
    mins = coerce_int(probation_minutes, DEFAULT_GATE_PROBATION_MINUTES)
    b_mins = coerce_int(boot_probation_minutes, DEFAULT_BOOT_PROBATION_MINUTES)
    if (cleared <= 0.0 or mins <= 0) and (boot_ts <= 0.0 or b_mins <= 0):
        return list(actions)
    eff_state = state if isinstance(state, GameState) else None
    status = compute_gate_probation_status(
        cleared,
        mins,
        now_ts=now_ts,
        state=eff_state,
        actions=actions,
        api_boot_ts=boot_ts,
        boot_probation_minutes=b_mins,
        full_boost=full_boost,
    )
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


def resolve_snapshot_boot_ts(
    api_boot_ts: float | None,
    seconds_since_api_boot: float | None,
    gate_probation: Mapping[str, object] | None,
    *,
    now_ts: float | None = None,
) -> float | None:
    """Resolve `api_boot_ts` from snapshot fields or `seconds_since_api_boot`."""
    if api_boot_ts is not None and api_boot_ts > 0.0:
        return api_boot_ts
    if isinstance(gate_probation, Mapping):
        gp_boot = coerce_finite_float(gate_probation.get("boot_ts"), 0.0)
        if gp_boot > 0.0:
            return gp_boot
    if seconds_since_api_boot is not None and seconds_since_api_boot >= 0.0:
        eff_now = coerce_finite_float(now_ts, 0.0) or time.time()
        return max(0.0, eff_now - seconds_since_api_boot)
    return None


def parse_bot_ctrl_boot_fields(
    bot_ctrl: Mapping[str, object],
) -> tuple[float | None, float | None]:
    """Extract `(api_boot_ts, seconds_since_api_boot)` from `/bot_status`."""
    boot_ts = coerce_finite_float(bot_ctrl.get("api_boot_ts"), 0.0)
    sec_raw = bot_ctrl.get("seconds_since_api_boot")
    sec_val: float | None = None
    if isinstance(sec_raw, (int, float)) and not isinstance(sec_raw, bool) and math.isfinite(float(sec_raw)):
        sec_val = max(0.0, float(sec_raw))
    return (boot_ts if boot_ts > 0.0 else None), sec_val


__all__ = [
    "ALLOWED_PROBATION_KINDS",
    "BOOT_PROBATION_HOLD_MARKER",
    "DEFAULT_BOOT_PROBATION_MINUTES",
    "DEFAULT_GATE_PROBATION_MINUTES",
    "GateProbationStatus",
    "MAX_BOOT_PROBATION_MINUTES",
    "MAX_GATE_PROBATION_MINUTES",
    "PROBATION_HOLD_MARKER",
    "apply_tick_gate_probation",
    "compute_gate_probation_status",
    "filter_actions_for_gate_probation",
    "has_probation_hold_marker",
    "is_action_allowed_during_gate_probation",
    "is_action_hostile_probation_overridden",
    "is_coords_hostile_probation_overridden",
    "parse_bot_ctrl_boot_fields",
    "parse_bot_ctrl_probation_fields",
    "resolve_open_hostile_override_planets",
    "resolve_seconds_since_api_boot",
    "resolve_seconds_since_gate_cleared",
    "resolve_snapshot_boot_ts",
    "resolve_snapshot_cleared_ts",
]
