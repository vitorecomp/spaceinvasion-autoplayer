"""Persistent hostile-attack alert lifecycle, 5m post-impact locks, and 2h enemy-SPY cadence."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass, field, replace
import logging
import math
import threading
import time
from weakref import WeakKeyDictionary

from backend.core.coercion import coerce_finite_float
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    ENEMY_SPY_WATCH_SECONDS,
    HOSTILE_IMPACT_LOCK_SECONDS,
    alert_remaining_seconds,
    alert_watch_key,
    is_attack_alert_active,
    is_enemy_spy_alert,
    is_hostile_attack_alert,
    resolve_alert_target_planets,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import FleetAlert, GameState
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS

_LOGGER = logging.getLogger(__name__)
PENDING_BATTLE_TTL_S: float = 3600.0
UNTIMED_ALERT_UNSEEN_TTL_SECONDS: float = 900.0
_IMPACT_EDGE_SKEW_S: float = 15.0


@dataclass
class WatchedAttackRecord:
    key: str
    alert: FleetAlert
    target_pids: tuple[int, ...]
    target_coords: str
    first_seen_ts: float
    last_seen_ts: float
    arrival_ts: float


@dataclass
class HostileLifecycleState:
    active_attacks: dict[str, WatchedAttackRecord] = field(default_factory=dict)
    pending_battle_checks: dict[str, WatchedAttackRecord] = field(default_factory=dict)
    impact_cooldown_until_by_pid: dict[int, float] = field(default_factory=dict)
    notified_defense_battles: dict[str, float] = field(default_factory=dict)
    expired_unseen_keys: dict[str, float] = field(default_factory=dict)
    notified_expired_unseen: dict[str, float] = field(default_factory=dict)
    last_valid_home_wall: float = 0.0
    last_valid_home_mono: float = 0.0
    enemy_spy_watch_until_ts: float = 0.0


HL_LOCK = threading.Lock()
_HL_BY_CTX: WeakKeyDictionary[BridgeContext, HostileLifecycleState] = WeakKeyDictionary()


def hl_rt(ctx: BridgeContext) -> HostileLifecycleState:
    """Return or create per-context hostile-lifecycle state."""
    with HL_LOCK:
        st = _HL_BY_CTX.get(ctx)
        if st is None:
            st = HostileLifecycleState()
            _HL_BY_CTX[ctx] = st
        return st


def resolve_bridge_now_wall(ctx: BridgeContext, state: GameState | None = None, now_ts: float | None = None) -> float:
    """Resolve effective UNIX timestamp honoring injected test clocks and synthetic state timestamps."""
    n_val = coerce_finite_float(now_ts, 0.0)
    if n_val > 0.0:
        return n_val
    from backend.runtime.bridge.operator_alerts import _get_rt

    rt_clock = _get_rt(ctx).clock
    if rt_clock is not None:
        clk_val = coerce_finite_float(rt_clock(), 0.0)
        if clk_val > 0.0:
            return clk_val
    wall = time.time()
    if state is not None:
        st_val = coerce_finite_float(state.timestamp, 0.0)
        if st_val > 0.0 and abs(st_val - wall) > 300.0:
            return st_val
    return wall


def resolve_unseen_ttl_now(ctx: BridgeContext, state: GameState | None = None, now_ts: float | None = None) -> float:
    """Resolve current time for unseen-TTL/age checks using injected clock, in-process monotonic delta, or wall."""
    n_val = coerce_finite_float(now_ts, 0.0)
    if n_val > 0.0:
        return n_val
    from backend.runtime.bridge.operator_alerts import _get_rt

    rt_clock = _get_rt(ctx).clock
    if rt_clock is not None:
        clk_val = coerce_finite_float(rt_clock(), 0.0)
        if clk_val > 0.0:
            return clk_val
    hl = hl_rt(ctx)
    with HL_LOCK:
        lv_wall, lv_mono = hl.last_valid_home_wall, hl.last_valid_home_mono
    if lv_wall > 0.0 and lv_mono > 0.0:
        return lv_wall + max(0.0, time.monotonic() - lv_mono)
    eff_st = state if state is not None else ctx.last_state
    wall = time.time()
    if eff_st is not None:
        st_val = coerce_finite_float(eff_st.timestamp, 0.0)
        if st_val > 0.0 and abs(st_val - wall) > 86400.0:
            return st_val
    return wall


def resolve_seconds_since_last_valid_home_observation(
    ctx: BridgeContext, *, now_ts: float | None = None
) -> float | None:
    """Return elapsed seconds since ``ctx.last_home_check_ts``, or ``None`` if home was never observed."""
    lhc = ctx.last_home_check_ts
    if not isinstance(lhc, (int, float)) or isinstance(lhc, bool) or not math.isfinite(lhc) or lhc <= 0.0:
        return None
    eff_now = resolve_unseen_ttl_now(ctx, ctx.last_state, now_ts)
    return round(max(0.0, eff_now - float(lhc)), 3)


def _normalize_attack_alert(alert: FleetAlert, *, eff_now: float) -> tuple[FleetAlert, float]:
    arr = coerce_finite_float(alert.arrival_ts, 0.0)
    if arr <= 0.0:
        rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
        if rem_s is not None and math.isfinite(rem_s) and rem_s > 0.0:
            arr = round(eff_now + rem_s, 3)
            alert = replace(alert, arrival_ts=arr)
    return alert, arr


def arm_impact_cooldowns(hl: HostileLifecycleState, pids: Sequence[int], until_ts: float, eff_now: float) -> None:
    """Record or extend post-impact fleet-lock expirations for threatened planet IDs."""
    if until_ts <= eff_now:
        return
    for pid in pids:
        pid_i = int(pid)
        if pid_i > 0 and until_ts > hl.impact_cooldown_until_by_pid.get(pid_i, 0.0):
            hl.impact_cooldown_until_by_pid[pid_i] = round(until_ts, 3)


def prune_cooldowns_locked(hl: HostileLifecycleState, eff_now: float) -> None:
    """Drop expired impact cooldowns and stale post-impact battle sync entries."""
    for pid in [p for p, u in hl.impact_cooldown_until_by_pid.items() if u <= eff_now]:
        hl.impact_cooldown_until_by_pid.pop(pid, None)
    for k in [
        wk
        for wk, rec in hl.pending_battle_checks.items()
        if rec.arrival_ts > 0.0 and (eff_now - rec.arrival_ts) > PENDING_BATTLE_TTL_S
    ]:
        hl.pending_battle_checks.pop(k, None)


def alert_details_base(rec: WatchedAttackRecord) -> dict[str, object]:
    """Build structured runtime-event metadata dictionary for a tracked hostile attack."""
    al = rec.alert
    return {
        "alert_key": rec.key,
        "mission": str(al.mission or "ATTACK"),
        "attacker": redact_text(str(al.attacker or ""))[:64],
        "attacker_id": al.attacker_id,
        "origin_coords": normalize_coords(str(al.origin_coords or "")) or None,
        "target_coords": rec.target_coords or normalize_coords(str(al.target_coords or "")) or None,
        "target_pids": [int(p) for p in rec.target_pids],
        "ships_detail": redact_text(str(al.ships_detail or ""))[:160],
        "first_seen_ts": round(rec.first_seen_ts, 3),
        "last_seen_ts": round(rec.last_seen_ts, 3),
        "arrival_ts": round(rec.arrival_ts, 3) if rec.arrival_ts > 0.0 else None,
    }


def emit_lifecycle_event(
    ctx: BridgeContext, kind: str, message: str, details: dict[str, object], *, eff_now: float
) -> None:
    """Append an immutable hostile-lifecycle row to ``runtime_events``."""
    try:
        from backend.runtime.bridge._ledgers_plan_eval import record_runtime_event

        record_runtime_event(ctx, kind, source="hostile_lifecycle", message=message, details=details, ts=eff_now)
    except BRIDGE_RUNTIME_ERRORS:
        _LOGGER.debug("Failed to record hostile lifecycle runtime event %s", kind, exc_info=True)


def peek_carried_hostile_alerts(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> tuple[FleetAlert, ...]:
    """Read active carried hostile attack alerts without mutating state or dispatching unseen-TTL alerts."""
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    hl = hl_rt(ctx)
    with HL_LOCK:
        return tuple(
            rec.alert
            for rec in hl.active_attacks.values()
            if rec.key not in hl.expired_unseen_keys and is_attack_alert_active(rec.alert, now_ts=eff_now)
        )


def get_carried_hostile_alerts(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> tuple[FleetAlert, ...]:
    """Return unexpired persisted/tracked hostile attack alerts for carry-forward across partial polls."""
    from backend.runtime.bridge._hostile_unseen_ttl import expire_unseen_untimed_alerts

    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    expire_unseen_untimed_alerts(ctx, state=state, now_ts=eff_now, dispatch_phone=True)
    hl = hl_rt(ctx)
    with HL_LOCK:
        return tuple(
            rec.alert for rec in hl.active_attacks.values() if is_attack_alert_active(rec.alert, now_ts=eff_now)
        )


def get_hostile_impact_cooldowns(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> dict[int, float]:
    """Return non-expired 5-minute post-impact planet lock timestamps keyed by ``planet_id``."""
    from backend.runtime.bridge._hostile_unseen_ttl import expire_unseen_untimed_alerts

    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    expire_unseen_untimed_alerts(ctx, state=state, now_ts=eff_now, dispatch_phone=True)
    hl = hl_rt(ctx)
    with HL_LOCK:
        prune_cooldowns_locked(hl, eff_now)
        return dict(hl.impact_cooldown_until_by_pid)


def get_enemy_spy_watch_until_ts(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> float:
    """Return active 2h enemy-SPY watch expiration timestamp, or ``0.0`` when inactive."""
    eff_st = state if state is not None else ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, eff_st, now_ts)
    hl = hl_rt(ctx)
    with HL_LOCK:
        until_ts = hl.enemy_spy_watch_until_ts
    if until_ts > eff_now:
        return round(until_ts, 3)
    if eff_st is not None and any(is_enemy_spy_alert(fa) for fa in (eff_st.fleet_alerts or ())):
        return round(eff_now + ENEMY_SPY_WATCH_SECONDS, 3)
    return 0.0


def is_enemy_spy_watch_active(
    ctx: BridgeContext, state: GameState | None = None, *, now_ts: float | None = None
) -> bool:
    """Return True during the 2-hour heightened watch after an enemy SPY alert."""
    return get_enemy_spy_watch_until_ts(ctx, state, now_ts=now_ts) > 0.0


def _resolve_missing_active_alerts_locked(
    hl: HostileLifecycleState,
    seen_keys: set[str],
    *,
    fetched_home: bool,
    eff_now: float,
    events_to_log: list[tuple[str, str, dict[str, object]]],
) -> None:
    for wkey in [k for k in hl.active_attacks if k not in seen_keys]:
        rec = hl.active_attacks[wkey]
        impact_reached = rec.arrival_ts > 0.0 and eff_now >= rec.arrival_ts
        near_impact = rec.arrival_ts > 0.0 and eff_now >= (rec.arrival_ts - _IMPACT_EDGE_SKEW_S)
        if impact_reached:
            hl.active_attacks.pop(wkey)
            arm_impact_cooldowns(hl, rec.target_pids, rec.arrival_ts + HOSTILE_IMPACT_LOCK_SECONDS, eff_now)
            hl.pending_battle_checks[wkey] = rec
        elif fetched_home:
            hl.active_attacks.pop(wkey)
            if near_impact:
                arm_impact_cooldowns(hl, rec.target_pids, eff_now + HOSTILE_IMPACT_LOCK_SECONDS, eff_now)
                if rec.arrival_ts <= 0.0:
                    rec.arrival_ts = eff_now
                hl.pending_battle_checks[wkey] = rec
            else:
                det = alert_details_base(rec)
                det.update({"outcome": "recalled", "resolved_ts": round(eff_now, 3)})
                events_to_log.append(
                    (
                        "hostile_alert_resolved",
                        f"Hostile attack recalled before impact -> [{rec.target_coords or '?'}]",
                        det,
                    )
                )


def sync_hostile_lifecycle_on_record(
    ctx: BridgeContext, state: GameState, *, fetched_home: bool, now_ts: float | None = None
) -> None:
    """Track hostile attack detections, recalls, impact transitions, and post-impact cooldowns."""
    from backend.runtime.bridge._hostile_unseen_ttl import (
        finalize_expired_unseen_effects,
        is_untimed_attack_alert,
        prune_expired_unseen_locked,
    )

    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    ttl_now = eff_now if fetched_home else resolve_unseen_ttl_now(ctx, state, now_ts)
    hub_id = resolve_starbase_hub_planet_id(state)
    hl = hl_rt(ctx)
    events_to_log: list[tuple[str, str, dict[str, object]]] = []
    with HL_LOCK:
        if fetched_home:
            hl.last_valid_home_wall = eff_now
            hl.last_valid_home_mono = time.monotonic()
        prune_cooldowns_locked(hl, eff_now)
        seen_keys: set[str] = set()
        for raw_alert in state.fleet_alerts or ():
            if is_enemy_spy_alert(raw_alert):
                spy_until = round(eff_now + ENEMY_SPY_WATCH_SECONDS, 3)
                if spy_until > hl.enemy_spy_watch_until_ts:
                    hl.enemy_spy_watch_until_ts = spy_until
                continue
            if not is_hostile_attack_alert(raw_alert):
                continue
            alert, eff_arr = _normalize_attack_alert(raw_alert, eff_now=eff_now)
            wkey = alert_watch_key(alert)
            if (
                not fetched_home
                and is_untimed_attack_alert(alert, arrival_ts=eff_arr)
                and wkey in hl.expired_unseen_keys
            ):
                continue
            if not is_attack_alert_active(alert, now_ts=eff_now):
                if wkey in hl.active_attacks:
                    rec = hl.active_attacks.pop(wkey)
                    if fetched_home:
                        rec.last_seen_ts = eff_now
                    if eff_arr > 0.0:
                        arm_impact_cooldowns(hl, rec.target_pids, eff_arr + HOSTILE_IMPACT_LOCK_SECONDS, eff_now)
                        hl.pending_battle_checks[wkey] = rec
                continue
            if fetched_home:
                hl.expired_unseen_keys.pop(wkey, None)
            seen_keys.add(wkey)
            targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
            target_pids = tuple(int(p.planet_id) for p in targets)
            target_coords = normalize_coords(str(alert.target_coords or "")) or (
                normalize_coords(targets[0].coords) if targets else ""
            )
            existing = hl.active_attacks.get(wkey)
            if existing is None:
                rec = WatchedAttackRecord(wkey, alert, target_pids, target_coords, eff_now, eff_now, eff_arr)
                hl.active_attacks[wkey] = rec
                atk_src = redact_text(str(alert.attacker or "unknown"))
                events_to_log.append(
                    (
                        "hostile_alert_detected",
                        f"Hostile attack detected -> [{target_coords or '?'}] by {atk_src}",
                        alert_details_base(rec),
                    )
                )
            else:
                existing.alert = alert
                if fetched_home:
                    existing.last_seen_ts = eff_now
                if target_pids:
                    existing.target_pids = target_pids
                if target_coords:
                    existing.target_coords = target_coords
                if eff_arr > 0.0:
                    existing.arrival_ts = eff_arr

        _resolve_missing_active_alerts_locked(
            hl, seen_keys, fetched_home=fetched_home, eff_now=eff_now, events_to_log=events_to_log
        )
        expired_unseen = prune_expired_unseen_locked(hl, ttl_now)
        suppressed_keys = set(hl.expired_unseen_keys)
    for kind, msg_s, det in events_to_log:
        emit_lifecycle_event(ctx, kind, msg_s, det, eff_now=eff_now)
    if any(k == "hostile_alert_detected" for k, _, _ in events_to_log):
        from backend.runtime.bridge._escape_fuel_runtime import invalidate_recent_hostile_alert_cache

        invalidate_recent_hostile_alert_cache(ctx)
    if any(k in {"hostile_alert_detected", "hostile_alert_resolved"} for k, _, _ in events_to_log):
        from backend.runtime.bridge._hostile_history import invalidate_hostile_attack_history_cache

        invalidate_hostile_attack_history_cache(ctx)
    if expired_unseen or suppressed_keys:
        finalize_expired_unseen_effects(
            ctx, expired_unseen, eff_now=ttl_now, expired_keys=suppressed_keys, dispatch_phone=True
        )


def apply_home_observation_fields(
    out: dict[str, object], ctx: BridgeContext, state: GameState | None = None
) -> dict[str, object]:
    """Attach canonical API home-observation age and enemy-SPY watch state if not already set."""
    out.setdefault("enemy_spy_watch_active", bool(is_enemy_spy_watch_active(ctx, state)))
    out.setdefault("seconds_since_last_valid_home_observation", resolve_seconds_since_last_valid_home_observation(ctx))
    return out
