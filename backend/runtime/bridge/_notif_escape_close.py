"""Escape and hostile-alert notification auto-soft-delete rules."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
from typing import TYPE_CHECKING

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    is_attack_alert_active,
    is_hostile_attack_alert,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import FleetAlert, GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    PENDING_BATTLE_TTL_S,
    hl_rt,
    resolve_bridge_now_wall,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

if TYPE_CHECKING:
    from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway

_LOGGER = logging.getLogger(__name__)
ESCAPE_ALERT_CATEGORIES: tuple[str, ...] = ("escape_blocked_no_slot", "escape_starbase_refused")


def _details_map(item: Mapping[str, object]) -> Mapping[str, object]:
    raw = item.get("details")
    return raw if isinstance(raw, Mapping) else {}


def _is_standing_starbase_refusal(item: Mapping[str, object], det: Mapping[str, object]) -> bool:
    if "standing_save" in det:
        return bool(det.get("standing_save"))
    return "standing save" in str(item.get("title") or "").lower()


def _confirmed_docked_s16_after_exec(
    state: GameState | None,
    *,
    planet_id: int,
    planet_coords: str,
    trusted_empty: bool = False,
) -> int | None:
    """Return confirmed docked `s16` on target planet in post-action state, or `None` if unknown."""
    if state is None:
        return None
    for planet in state.planets or ():
        nc = normalize_coords(str(planet.coords or ""))
        if (planet_id > 0 and int(planet.planet_id) == planet_id) or (planet_coords and nc == planet_coords):
            if not (trusted_empty or bool(planet.ships) or bool(planet.ship_offers)):
                return None
            return max(0, safe_api_int((planet.ships or {}).get("s16"), 0))
    return None


def dismiss_escape_alerts_for_planet(
    db: RuntimeDatabaseGateway,
    *,
    state: GameState | None,
    planet_id: int,
    planet_coords: str,
    is_standing_exec: bool,
    trusted_updated: bool,
    who: str,
    why: str,
    ts: float,
) -> int:
    """Auto soft-delete matching escape alerts on clean `ESCAPE_FLIGHT`, preserving unlaunched `s16` / mode split."""
    docked_s16 = _confirmed_docked_s16_after_exec(
        state,
        planet_id=planet_id,
        planet_coords=planet_coords,
        trusted_empty=trusted_updated,
    )
    s16_confirmed_zero = docked_s16 == 0
    rows = db.get_notifications(status="active", categories=ESCAPE_ALERT_CATEGORIES, limit=500)
    matched_ids: list[int] = []
    for item in rows:
        if not isinstance(item, Mapping):
            continue
        cat = str(item.get("category") or "")
        if cat not in ESCAPE_ALERT_CATEGORIES:
            continue
        det = _details_map(item)
        rc = normalize_coords(str(item.get("planet_coords") or det.get("planet_coords") or ""))
        rpid = safe_api_int(det.get("planet_id"), 0)
        if not ((planet_coords and rc == planet_coords) or (planet_id > 0 and rpid == planet_id)):
            continue
        if cat == "escape_blocked_no_slot":
            if is_standing_exec:
                continue
        elif cat == "escape_starbase_refused":
            if _is_standing_starbase_refusal(item, det) != is_standing_exec or not s16_confirmed_zero:
                continue
        if (nid := safe_api_int(item.get("id"), 0)) > 0:
            matched_ids.append(nid)
    if not matched_ids:
        return 0
    return int(db.dismiss_notifications_by_ids(matched_ids, who=who, why=why, ts=ts))


def _record_alert_targets(
    alert: FleetAlert,
    *,
    state: GameState | None,
    hub_id: int | None,
    attack_coords: set[str],
    attack_pids: set[int],
    extra_pids: tuple[int, ...] = (),
    extra_coords: str = "",
) -> None:
    tc = normalize_coords(str(alert.target_coords or extra_coords or ""))
    if tc:
        attack_coords.add(tc)
    for pid in extra_pids:
        if int(pid) > 0:
            attack_pids.add(int(pid))
    if state is not None:
        for tgt in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id):
            attack_pids.add(int(tgt.planet_id))
            if tgt.coords:
                attack_coords.add(normalize_coords(str(tgt.coords)))


def _collect_active_attack_targets(
    ctx: BridgeContext,
    state: GameState | None,
    *,
    eff_now: float,
) -> tuple[set[str], set[int], dict[str, int]]:
    """Collect active AND pending-battle hostile targets across `fleet_alerts`, `active_attacks`, and `pending_battle_checks`."""
    attack_coords: set[str] = set()
    attack_pids: set[int] = set()
    docked_s16: dict[str, int] = {}
    if state is not None:
        for p in state.planets or ():
            nc = normalize_coords(str(p.coords or ""))
            if nc and (bool(p.ships) or bool(p.ship_offers)):
                docked_s16[nc] = max(0, safe_api_int((p.ships or {}).get("s16"), 0))
    hub_id = resolve_starbase_hub_planet_id(state) if state is not None else None
    if state is not None:
        for alert in state.fleet_alerts or ():
            if is_hostile_attack_alert(alert) and is_attack_alert_active(alert, now_ts=eff_now):
                _record_alert_targets(
                    alert, state=state, hub_id=hub_id, attack_coords=attack_coords, attack_pids=attack_pids
                )
    hl = hl_rt(ctx)
    with HL_LOCK:
        active_recs = list(hl.active_attacks.values())
        pending_recs = list(hl.pending_battle_checks.values())
    for rec in active_recs:
        _record_alert_targets(
            rec.alert,
            state=state,
            hub_id=hub_id,
            attack_coords=attack_coords,
            attack_pids=attack_pids,
            extra_pids=rec.target_pids,
            extra_coords=rec.target_coords,
        )
    for rec in pending_recs:
        if rec.arrival_ts > 0.0 and (eff_now - rec.arrival_ts) > PENDING_BATTLE_TTL_S:
            continue
        _record_alert_targets(
            rec.alert,
            state=state,
            hub_id=hub_id,
            attack_coords=attack_coords,
            attack_pids=attack_pids,
            extra_pids=rec.target_pids,
            extra_coords=rec.target_coords,
        )
    return attack_coords, attack_pids, docked_s16


def resolve_hostile_escape_notifications_locked(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    resolved_alert_keys: Sequence[str] = (),
    target_coords: Sequence[str] = (),
    reason_text: str = "Hostile alert resolved",
    fetched_home: bool = False,
    now_ts: float | None = None,
) -> int:
    """Auto soft-delete resolved `escape_blocked_no_slot` and `escape_starbase_refused` alerts."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return 0
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    resolved_keys = {str(k).strip() for k in resolved_alert_keys if str(k or "").strip()}
    resolved_coords = {nc for c in target_coords if (nc := normalize_coords(str(c or "")))}
    if not resolved_keys and not resolved_coords and not fetched_home:
        return 0
    active_coords, active_pids, docked_s16 = _collect_active_attack_targets(ctx, eff_state, eff_now=eff_now)
    try:
        rows = ctx.db.get_notifications(status="active", categories=ESCAPE_ALERT_CATEGORIES, limit=500)
        groups: dict[str, list[int]] = {}
        for item in rows:
            if not isinstance(item, Mapping) or item.get("category") not in ESCAPE_ALERT_CATEGORIES:
                continue
            nid = safe_api_int(item.get("id"), 0)
            if nid <= 0:
                continue
            cat = str(item.get("category") or "")
            det = _details_map(item)
            rc = normalize_coords(str(item.get("planet_coords") or det.get("planet_coords") or ""))
            rpid = safe_api_int(det.get("planet_id"), 0)
            akey = str(det.get("alert_key") or "").strip()
            if not rc and rpid <= 0:
                planet_clear = not active_coords and not active_pids
            else:
                planet_clear = (not rc or rc not in active_coords) and (rpid <= 0 or rpid not in active_pids)
            matched_why: str | None = None
            if cat == "escape_blocked_no_slot":
                if planet_clear and ((akey and akey in resolved_keys) or (rc and rc in resolved_coords)):
                    matched_why = reason_text
                elif fetched_home and eff_state is not None and planet_clear:
                    matched_why = f"Hostile alert cleared on [{rc or rpid or 'planet'}]"
            elif cat == "escape_starbase_refused":
                if eff_state is not None and rc and rc in docked_s16 and docked_s16[rc] <= 0:
                    matched_why = f"No starbases remain docked at [{rc}]"
                elif not _is_standing_starbase_refusal(item, det) and planet_clear:
                    if (akey and akey in resolved_keys) or (rc and rc in resolved_coords):
                        matched_why = reason_text
                    elif fetched_home and eff_state is not None:
                        matched_why = f"Hostile alert cleared on [{rc or rpid or 'planet'}]"
            if matched_why is not None:
                groups.setdefault(matched_why, []).append(nid)
        closed = 0
        for why_s, ids in groups.items():
            closed += int(ctx.db.dismiss_notifications_by_ids(ids, who="bot:hostile_lifecycle", why=why_s, ts=eff_now))
        if closed > 0:
            ctx.invalidate_dashboard_cache()
        return closed
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed resolving hostile escape notifications", exc_info=True)
        return 0


__all__ = [
    "ESCAPE_ALERT_CATEGORIES",
    "dismiss_escape_alerts_for_planet",
    "resolve_hostile_escape_notifications_locked",
]
