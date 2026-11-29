"""Immutable ``runtime_events`` counter when a planned P0 escape cannot launch for lack of a fleet slot."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    alert_watch_key,
    is_attack_alert_active,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import FleetAlert, GameState, PlanetState, PlannedAction
from backend.core.redaction import redact_text
from backend.core.standing_save import is_standing_save_action
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall

_LOGGER = logging.getLogger(__name__)
_DEDUP_TTL_SECONDS: float = 3600.0
_LOCK = threading.Lock()
_SEEN_BY_CTX: WeakKeyDictionary[BridgeContext, dict[tuple[str, int], float]] = WeakKeyDictionary()


def _seen_map(ctx: BridgeContext) -> dict[tuple[str, int], float]:
    seen = _SEEN_BY_CTX.get(ctx)
    if seen is None:
        seen = {}
        _SEEN_BY_CTX[ctx] = seen
    return seen


def _find_primary_alert_for_planet(
    state: GameState,
    planet: PlanetState,
    *,
    eff_now: float,
) -> tuple[FleetAlert | None, float | None]:
    hub_id = resolve_starbase_hub_planet_id(state)
    pid = int(planet.planet_id)
    best_alert: FleetAlert | None = None
    best_rem: float | None = None
    for alert in state.fleet_alerts or ():
        if not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        if not any(int(t.planet_id) == pid for t in targets):
            continue
        rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
        if best_alert is None or (rem_s is not None and (best_rem is None or rem_s < best_rem)):
            best_alert = alert
            best_rem = rem_s
    return best_alert, best_rem


def record_escape_blocked_no_slot(
    ctx: BridgeContext,
    state: GameState,
    *,
    planet: PlanetState | None,
    slots_used: int,
    slots_max: int,
    stage: str = "plan",
    now_ts: float | None = None,
) -> bool:
    """Append a deduped ``escape_blocked_no_slot`` row to ``runtime_events`` for a slot-blocked P0 escape."""
    if planet is None or ctx.db is None:
        return False
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    primary_alert, rem_s = _find_primary_alert_for_planet(state, planet, eff_now=eff_now)
    pid = int(planet.planet_id)
    alert_key = alert_watch_key(primary_alert) if primary_alert is not None else f"no_alert:{pid}"
    dedup_key = (alert_key, pid)
    with _LOCK:
        seen = _seen_map(ctx)
        for k in [k0 for k0, ts_v in seen.items() if (eff_now - ts_v) > _DEDUP_TTL_SECONDS or ts_v > eff_now]:
            seen.pop(k, None)
        if dedup_key in seen:
            return False
        seen[dedup_key] = eff_now

    coords = normalize_coords(str(planet.coords or "")) or str(planet.coords or "").strip()
    pname = redact_text(str(planet.name or ""))[:64]
    attacker = redact_text(str(primary_alert.attacker or ""))[:64] if primary_alert is not None else ""
    sec_to_impact = round(float(rem_s), 1) if (rem_s is not None and math.isfinite(rem_s) and rem_s >= 0.0) else None
    impact_txt = f", {int(round(sec_to_impact))}s to impact" if sec_to_impact is not None else ""
    message = (
        f"P0 escape blocked (no free fleet slot) on {pname or 'planet'} [{coords or pid}] "
        f"({int(slots_used)}/{int(slots_max)} slots used{impact_txt})"
    )
    details: dict[str, object] = {
        "planet_id": pid,
        "planet_coords": coords or None,
        "planet_name": pname or None,
        "slots_used": int(slots_used),
        "slots_max": int(slots_max),
        "seconds_to_impact": sec_to_impact,
        "alert_key": alert_key,
        "attacker": attacker or None,
        "stage": str(stage or "plan"),
    }
    try:
        from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

        record_runtime_event(
            ctx,
            "escape_blocked_no_slot",
            source="hostile_lifecycle",
            message=message,
            details=details,
            ts=eff_now,
        )
        ctx.db.create_or_bump_notification(
            title=f"P0 escape blocked (no free fleet slot) on {pname or 'planet'} [{coords or pid}]"[:180],
            message=message,
            help_prompt=(
                f"{message}. Free a fleet slot in the game browser or recall an idle fleet so docked ships can escape."
            ),
            severity="error",
            category="escape_blocked_no_slot",
            action_kind="ESCAPE_FLIGHT",
            planet_coords=coords,
            target_name=f"P0 escape ({attacker})" if attacker else "P0 escape",
            dedupe_key=f"escape_blocked_no_slot:{alert_key}:{pid}",
            details=details,
            ts=eff_now,
        )
        return True
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to record escape_blocked_no_slot runtime event", exc_info=True)
        return False


_P0_SLOT_HOLD_NEEDLES: tuple[str, ...] = (
    "[hold: fleet slots",
    "[hold: fleet slot",
    "fleet slot cooldown",
    "fleet slots busy",
    "no free fleet slot",
    "fleet bases full",
    "too many fleets",
)


def note_p0_escape_slot_hold_if_blocked(
    ctx: BridgeContext,
    state: GameState,
    action: PlannedAction,
    planet: PlanetState | None,
    *,
    used_slots: int,
    phys_slots: int,
) -> bool:
    """Emit `escape_blocked_no_slot` + error notification if a P0 escape is held or blocked for slots."""
    if planet is None:
        return False
    rsn_l = str(action.reason or "").lower()
    held_for_slots = (not action.executable_now) and any(needle in rsn_l for needle in _P0_SLOT_HOLD_NEEDLES)
    if not action.executable_now and not held_for_slots:
        return False
    fsc_map = ctx.fleet_slot_cooldown_until
    cd_rem = float(fsc_map.get(int(planet.planet_id), 0.0)) - time.monotonic() if isinstance(fsc_map, Mapping) else 0.0
    if not held_for_slots and used_slots < phys_slots:
        return False
    stage = "cooldown" if (cd_rem > 0.0 and used_slots < phys_slots) else "plan"
    eff_used = max(used_slots, phys_slots) if held_for_slots else used_slots
    return record_escape_blocked_no_slot(
        ctx,
        state,
        planet=planet,
        slots_used=eff_used,
        slots_max=phys_slots,
        stage=stage,
    )


def record_p0_escape_abort_if_slot_busy(
    ctx: BridgeContext,
    state: GameState,
    action: PlannedAction,
    abort_msg: str,
    *,
    used_slots: int,
    phys_slots: int,
    busy_markers: tuple[str, ...],
    stage: str = "execute",
) -> bool:
    """Emit `escape_blocked_no_slot` + error notification if a P0 escape aborted for slots/cooldown."""
    if action.kind != "ESCAPE_FLIGHT" or is_standing_save_action(action):
        return False
    msg_l = str(abort_msg or "").lower()
    if (
        not any(m in msg_l for m in busy_markers)
        and "no free fleet slot" not in msg_l
        and "fleet slot" not in msg_l
        and "cooldown" not in msg_l
    ):
        return False
    ori = next((p for p in (state.planets or ()) if p.planet_id == action.planet_id), None)
    if ori is None:
        return False
    return record_escape_blocked_no_slot(
        ctx, state, planet=ori, slots_used=max(used_slots, phys_slots), slots_max=phys_slots, stage=stage
    )


__all__ = [
    "note_p0_escape_slot_hold_if_blocked",
    "record_escape_blocked_no_slot",
    "record_p0_escape_abort_if_slot_busy",
]
