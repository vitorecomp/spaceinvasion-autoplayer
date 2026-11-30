"""Automatic notification soft-delete (`dismissed`) lifecycle rules and `details.resolution` writers."""

from __future__ import annotations

from collections.abc import Mapping
import logging
import time
from typing import TYPE_CHECKING
from weakref import WeakKeyDictionary

from backend.core.coords import normalize_coords
from backend.core.model import GameState
from backend.core.notifications import INFO_NOTIFICATION_TTL_SECONDS
from backend.core.standing_save import is_standing_save_reason
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, bounded_api_str, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import resolve_bridge_now_wall
from backend.runtime.bridge._notif_escape_close import (
    dismiss_escape_alerts_for_planet,
    resolve_hostile_escape_notifications_locked,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked
from backend.session.executor import ExecutionResult

if TYPE_CHECKING:
    from backend.runtime.bridge._db_gateway import RuntimeDatabaseGateway

_LOGGER = logging.getLogger(__name__)
_INFO_PRUNE_THROTTLE_SECONDS: float = 60.0
_LAST_INFO_PRUNE_BY_CTX: WeakKeyDictionary[BridgeContext, float] = WeakKeyDictionary()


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
        rows = db.get_notifications(
            status="active",
            categories=categories,
            dedupe_keys=dedupe_keys,
            limit=500,
        )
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
    eff_state = state if state is not None else res.updated_state
    eff_now = resolve_bridge_now_wall(ctx, eff_state if eff_state is not None else ctx.last_state, now_ts)
    pid = safe_api_int(act.planet_id if act is not None else 0, 0)
    eff_coords = _resolve_action_coords(
        eff_state if eff_state is not None else ctx.last_state,
        act.planet_coords if act is not None else "",
        pid,
    )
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
            closed += dismiss_escape_alerts_for_planet(
                ctx.db,
                state=eff_state,
                planet_id=pid,
                planet_coords=eff_coords,
                is_standing_exec=bool(act is not None and is_standing_save_reason(str(act.reason or ""))),
                trusted_updated=isinstance(res.updated_state, GameState),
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
        rows = ctx.db.get_notifications(
            status="active",
            categories=("furnace_duty_low",),
            limit=500,
        )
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
