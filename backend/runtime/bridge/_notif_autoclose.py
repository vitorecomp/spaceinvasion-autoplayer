"""Automatic notification soft-delete (`dismissed`) lifecycle rules and `details.resolution` writers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import time
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    is_attack_alert_active,
    is_hostile_attack_alert,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import GameState
from backend.core.notifications import INFO_NOTIFICATION_TTL_SECONDS
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.executor import ExecutionResult

if TYPE_CHECKING:
    from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway

_LOGGER = logging.getLogger(__name__)
_INFO_PRUNE_THROTTLE_SECONDS: float = 60.0
_LAST_INFO_PRUNE_BY_CTX: WeakKeyDictionary[BridgeContext, float] = WeakKeyDictionary()
_ESCAPE_ALERT_CATEGORIES: frozenset[str] = frozenset({"escape_blocked_no_slot", "escape_starbase_refused"})


def _details_map(item: Mapping[str, object]) -> Mapping[str, object]:
    raw = item.get("details")
    return raw if isinstance(raw, Mapping) else {}


def ack_gate_notifications_with_resolution_locked(
    db: RuntimeDatabaseGateway | None,
    *,
    dedupe_keys: tuple[str, ...],
    categories: tuple[str, ...],
    who: str = "bot:gate_resume",
    why: str = "Gate cleared and bot resumed",
    now_ts: float | None = None,
) -> int:
    """Soft-delete active gate/login notifications matching `dedupe_keys` or `categories`."""
    if db is None:
        return 0
    eff_now = time.time() if now_ts is None else float(now_ts)
    try:
        rows = db.get_notifications(status="active", limit=100)
        matched_ids = [
            nid
            for item in rows
            if isinstance(item, Mapping)
            and (item.get("dedupe_key") in dedupe_keys or item.get("category") in categories)
            and (nid := safe_api_int(item.get("id"), 0)) > 0
        ]
        if not matched_ids:
            return 0
        return int(db.dismiss_notifications_by_ids(matched_ids, who=who, why=why, ts=eff_now))
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed to soft-delete gate notifications", exc_info=True)
        return 0


def _resolve_action_coords(state: GameState | None, act_coords: object, planet_id: object) -> str:
    raw_c = str(act_coords or "").strip()
    if raw_c:
        return normalize_coords(raw_c)
    pid = safe_api_int(planet_id, 0)
    if state is not None and pid > 0:
        for planet in state.planets or ():
            if int(planet.planet_id) == pid and planet.coords:
                return normalize_coords(str(planet.coords))
    return ""


def _dismiss_escape_alerts_for_planet(
    db: RuntimeDatabaseGateway,
    *,
    planet_id: int,
    planet_coords: str,
    who: str,
    why: str,
    ts: float,
) -> int:
    rows = db.get_notifications(status="active", limit=100)
    matched_ids: list[int] = []
    for item in rows:
        if not isinstance(item, Mapping) or item.get("category") not in _ESCAPE_ALERT_CATEGORIES:
            continue
        det = _details_map(item)
        rc = normalize_coords(str(item.get("planet_coords") or det.get("planet_coords") or ""))
        rpid = safe_api_int(det.get("planet_id"), 0)
        if (planet_coords and rc == planet_coords) or (planet_id > 0 and rpid == planet_id):
            if (nid := safe_api_int(item.get("id"), 0)) > 0:
                matched_ids.append(nid)
    if not matched_ids:
        return 0
    return int(db.dismiss_notifications_by_ids(matched_ids, who=who, why=why, ts=ts))


def reconcile_action_aborted_notifications_locked(
    ctx: BridgeContext,
    *,
    cmd: str,
    state: GameState | None,
    res: ExecutionResult,
    source: str = "api",
    now_ts: float | None = None,
) -> int:
    """Auto soft-delete matching `action_aborted` (and escape) rows once an action executes cleanly."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx) or res.dry_run or not (res.executed and res.validated):
        return 0
    act = res.action
    kind_s = bounded_api_str(act.kind if act is not None else cmd, default=cmd).strip().upper()[:32]
    if not kind_s:
        return 0
    eff_state = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state, now_ts)
    pid = safe_api_int(act.planet_id if act is not None else 0, 0)
    eff_coords = _resolve_action_coords(eff_state, act.planet_coords if act is not None else "", pid)
    tname_s = bounded_api_str(act.target_name if act is not None else "", default="")[:80]
    loc_label = eff_coords or (f"planet:{pid}" if pid > 0 else "global")
    why = f"{kind_s} executed cleanly on [{loc_label}]"
    if tname_s:
        why = f"{why} ({tname_s})"
    if source and source != "api":
        why = f"{why} [{source}]"
    try:
        closed = int(
            ctx.db.dismiss_aborted_notifications(
                action_kind=kind_s,
                planet_coords=eff_coords,
                who="bot:executor",
                why=why,
                ts=eff_now,
            )
        )
        if kind_s == "ESCAPE_FLIGHT":
            closed += _dismiss_escape_alerts_for_planet(
                ctx.db,
                planet_id=pid,
                planet_coords=eff_coords,
                who="bot:executor",
                why=why,
                ts=eff_now,
            )
        if closed > 0:
            ctx.invalidate_dashboard_cache()
        return closed
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed reconciling action_aborted notifications", exc_info=True)
        return 0


def _collect_active_attack_targets(
    state: GameState | None, *, eff_now: float
) -> tuple[set[str], set[int], dict[str, int]]:
    attack_coords: set[str] = set()
    attack_pids: set[int] = set()
    docked_s16: dict[str, int] = {}
    if state is None:
        return attack_coords, attack_pids, docked_s16
    for p in state.planets or ():
        nc = normalize_coords(str(p.coords or ""))
        if nc:
            docked_s16[nc] = max(0, safe_api_int((p.ships or {}).get("s16"), 0))
    hub_id = resolve_starbase_hub_planet_id(state)
    for alert in state.fleet_alerts or ():
        if not is_hostile_attack_alert(alert) or not is_attack_alert_active(alert, now_ts=eff_now):
            continue
        tc = normalize_coords(str(alert.target_coords or ""))
        if tc:
            attack_coords.add(tc)
        for tgt in resolve_alert_target_planets(state, alert, hub_planet_id=hub_id):
            attack_pids.add(int(tgt.planet_id))
            if tgt.coords:
                attack_coords.add(normalize_coords(str(tgt.coords)))
    return attack_coords, attack_pids, docked_s16


def _is_standing_starbase_refusal(item: Mapping[str, object], det: Mapping[str, object]) -> bool:
    if "standing_save" in det:
        return bool(det.get("standing_save"))
    return "standing save" in str(item.get("title") or "").lower()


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
    active_coords, active_pids, docked_s16 = _collect_active_attack_targets(eff_state, eff_now=eff_now)
    try:
        rows = ctx.db.get_notifications(status="active", limit=100)
        groups: dict[str, list[int]] = {}
        for item in rows:
            if not isinstance(item, Mapping):
                continue
            cat = str(item.get("category") or "")
            if cat not in _ESCAPE_ALERT_CATEGORIES:
                continue
            nid = safe_api_int(item.get("id"), 0)
            if nid <= 0:
                continue
            det = _details_map(item)
            rc = normalize_coords(str(item.get("planet_coords") or det.get("planet_coords") or ""))
            rpid = safe_api_int(det.get("planet_id"), 0)
            akey = str(det.get("alert_key") or "").strip()
            planet_clear = (not rc or rc not in active_coords) and (rpid <= 0 or rpid not in active_pids)
            matched_why: str | None = None
            if cat == "escape_blocked_no_slot":
                if (akey and akey in resolved_keys) or (rc and rc in resolved_coords and planet_clear):
                    matched_why = reason_text
                elif fetched_home and eff_state is not None and planet_clear:
                    matched_why = f"Hostile alert cleared on [{rc or rpid or 'planet'}]"
            elif cat == "escape_starbase_refused":
                if eff_state is not None and rc and rc in docked_s16 and docked_s16[rc] <= 0:
                    matched_why = f"No starbases remain docked at [{rc}]"
                elif not _is_standing_starbase_refusal(item, det):
                    if (akey and akey in resolved_keys) or (rc and rc in resolved_coords and planet_clear):
                        matched_why = reason_text
                    elif fetched_home and eff_state is not None and planet_clear:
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


def prune_expired_info_notifications_locked(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
    max_age_seconds: float = INFO_NOTIFICATION_TTL_SECONDS,
    force: bool = False,
) -> int:
    """Soft-delete non-action `info` rows older than 24h using context clock (throttled per 60s)."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return 0
    eff_now = resolve_bridge_now_wall(ctx, state if state is not None else ctx.last_state, now_ts)
    last_ts = _LAST_INFO_PRUNE_BY_CTX.get(ctx)
    if not force and last_ts is not None and abs(eff_now - last_ts) < _INFO_PRUNE_THROTTLE_SECONDS:
        return 0
    _LAST_INFO_PRUNE_BY_CTX[ctx] = eff_now
    try:
        closed = int(
            ctx.db.dismiss_expired_info_notifications(
                now_ts=eff_now,
                max_age_seconds=max_age_seconds,
                who="bot:info_ttl",
                why="Auto-dismissed info notification after 24h",
            )
        )
        if closed > 0:
            ctx.invalidate_dashboard_cache()
        return closed
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed pruning expired info notifications", exc_info=True)
        return 0


def dismiss_furnace_duty_alerts_locked(
    ctx: BridgeContext,
    *,
    why: str,
    now_ts: float | None = None,
) -> int:
    """Soft-delete active `furnace_duty_low` alerts once Blast furnace duty recovers."""
    if ctx.db is None or is_universe_mismatch_blocked(ctx):
        return 0
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    try:
        rows = ctx.db.get_notifications(status="active", limit=50)
        ids = [
            nid
            for item in rows
            if isinstance(item, Mapping)
            and item.get("category") == "furnace_duty_low"
            and (nid := safe_api_int(item.get("id"), 0)) > 0
        ]
        if not ids:
            return 0
        closed = int(ctx.db.dismiss_notifications_by_ids(ids, who="bot:furnace_watchdog", why=why, ts=eff_now))
        if closed > 0:
            ctx.invalidate_dashboard_cache()
        return closed
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.warning("Failed dismissing furnace_duty_low notifications", exc_info=True)
        return 0


__all__ = [
    "ack_gate_notifications_with_resolution_locked",
    "dismiss_furnace_duty_alerts_locked",
    "prune_expired_info_notifications_locked",
    "reconcile_action_aborted_notifications_locked",
    "resolve_hostile_escape_notifications_locked",
]
