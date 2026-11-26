"""PostgreSQL runtime serialization and restart hydration for hostile lifecycle state."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, replace

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    HOSTILE_IMPACT_LOCK_SECONDS,
    alert_watch_key,
    is_attack_alert_active,
    is_hostile_attack_alert,
    merge_hostile_attack_alerts,
)
from backend.core.model import FleetAlert
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    PENDING_BATTLE_TTL_S,
    WatchedAttackRecord,
    arm_impact_cooldowns,
    hl_rt,
    prune_cooldowns_locked,
)

_NOTIFIED_BATTLE_TTL_S: float = 7.0 * 86400.0


def _rec_to_json(rec: WatchedAttackRecord) -> dict[str, object]:
    return {
        "key": rec.key,
        "alert": asdict(rec.alert),
        "target_pids": [int(p) for p in rec.target_pids],
        "target_coords": rec.target_coords,
        "first_seen_ts": round(rec.first_seen_ts, 3),
        "last_seen_ts": round(rec.last_seen_ts, 3),
        "arrival_ts": round(rec.arrival_ts, 3),
    }


def _rec_from_json(raw: object) -> WatchedAttackRecord | None:
    if not isinstance(raw, Mapping) or not isinstance(al_raw := raw.get("alert"), Mapping):
        return None
    att_id_raw, row_id_raw = al_raw.get("attacker_id"), al_raw.get("row_id")
    rem_raw, arr_raw = al_raw.get("remaining_seconds"), al_raw.get("arrival_ts")
    rem_val = safe_api_float(rem_raw, -1.0) if rem_raw is not None else -1.0
    alert = FleetAlert(
        mission=str(al_raw.get("mission") or "ATTACK"),
        hostile=bool(al_raw.get("hostile", True)),
        summary=str(al_raw.get("summary") or ""),
        target_coords=str(al_raw.get("target_coords") or ""),
        target_name=str(al_raw.get("target_name") or ""),
        origin_coords=str(al_raw.get("origin_coords") or ""),
        origin_name=str(al_raw.get("origin_name") or ""),
        attacker=str(al_raw.get("attacker") or ""),
        attacker_id=safe_api_int(att_id_raw, 0) or None if att_id_raw is not None else None,
        remaining_seconds=rem_val if rem_val >= 0.0 else None,
        arrival_ts=safe_api_float(arr_raw, 0.0) or None if arr_raw is not None else None,
        ships_detail=str(al_raw.get("ships_detail") or ""),
        row_id=safe_api_int(row_id_raw, 0) or None if row_id_raw is not None else None,
        source=str(al_raw.get("source") or "home"),
    )
    key = str(raw.get("key") or alert_watch_key(alert)).strip()
    if not key:
        return None
    pids = tuple(p for x in (raw.get("target_pids") or ()) if (p := safe_api_int(x, 0)) > 0)
    return WatchedAttackRecord(
        key=key,
        alert=alert,
        target_pids=pids,
        target_coords=normalize_coords(str(raw.get("target_coords") or alert.target_coords or "")),
        first_seen_ts=safe_api_float(raw.get("first_seen_ts"), 0.0),
        last_seen_ts=safe_api_float(raw.get("last_seen_ts"), 0.0),
        arrival_ts=safe_api_float(raw.get("arrival_ts"), 0.0),
    )


def serialize_hostile_lifecycle_payload(ctx: BridgeContext, *, now_wall: float) -> dict[str, object]:
    """Serialize active hostile alerts, post-impact locks, and pending battle checks for PostgreSQL."""
    hl = hl_rt(ctx)
    with HL_LOCK:
        prune_cooldowns_locked(hl, now_wall)
        return {
            "hostile_active_attacks": [
                _rec_to_json(rec)
                for rec in hl.active_attacks.values()
                if is_attack_alert_active(rec.alert, now_ts=now_wall)
            ],
            "hostile_pending_battle_checks": [_rec_to_json(rec) for rec in hl.pending_battle_checks.values()],
            "hostile_impact_cooldown_until_by_pid": {
                str(int(pid)): round(float(until), 3)
                for pid, until in hl.impact_cooldown_until_by_pid.items()
                if pid > 0 and until > now_wall
            },
            "hostile_notified_defense_battles": {
                str(k): round(float(ts_v), 3)
                for k, ts_v in hl.notified_defense_battles.items()
                if k and (now_wall - ts_v) <= _NOTIFIED_BATTLE_TTL_S
            },
            "hostile_enemy_spy_watch_until_ts": (
                round(float(hl.enemy_spy_watch_until_ts), 3) if hl.enemy_spy_watch_until_ts > now_wall else 0.0
            ),
        }


def hydrate_hostile_lifecycle_payload(ctx: BridgeContext, rt: Mapping[str, object], *, now_wall: float) -> None:
    """Restore persisted active hostile alerts, post-impact locks, and merge onto ``ctx.last_state``."""
    hl = hl_rt(ctx)
    loaded_active: dict[str, WatchedAttackRecord] = {}
    raw_active = rt.get("hostile_active_attacks")
    if isinstance(raw_active, Sequence) and not isinstance(raw_active, (str, bytes)):
        for item in raw_active:
            rec = _rec_from_json(item)
            if rec is None:
                continue
            if is_attack_alert_active(rec.alert, now_ts=now_wall):
                loaded_active[rec.key] = rec
            elif rec.arrival_ts > 0.0 and (now_wall - rec.arrival_ts) <= PENDING_BATTLE_TTL_S:
                with HL_LOCK:
                    hl.pending_battle_checks[rec.key] = rec
                    arm_impact_cooldowns(hl, rec.target_pids, rec.arrival_ts + HOSTILE_IMPACT_LOCK_SECONDS, now_wall)
    loaded_pending: dict[str, WatchedAttackRecord] = {}
    raw_pending = rt.get("hostile_pending_battle_checks")
    if isinstance(raw_pending, Sequence) and not isinstance(raw_pending, (str, bytes)):
        for item in raw_pending:
            rec = _rec_from_json(item)
            if rec is not None and (rec.arrival_ts <= 0.0 or (now_wall - rec.arrival_ts) <= PENDING_BATTLE_TTL_S):
                loaded_pending[rec.key] = rec
    raw_cds = rt.get("hostile_impact_cooldown_until_by_pid")
    loaded_cds = (
        {
            pid: round(u, 3)
            for rk, rv in raw_cds.items()
            if (pid := safe_api_int(rk, 0)) > 0 and (u := safe_api_float(rv, 0.0)) > now_wall
        }
        if isinstance(raw_cds, Mapping)
        else {}
    )
    raw_not = rt.get("hostile_notified_defense_battles")
    loaded_not = (
        {
            str(k): round(ts_v, 3)
            for k, v in raw_not.items()
            if str(k) and 0.0 <= (now_wall - (ts_v := safe_api_float(v, 0.0))) <= _NOTIFIED_BATTLE_TTL_S
        }
        if isinstance(raw_not, Mapping)
        else {}
    )
    spy_until_raw = safe_api_float(rt.get("hostile_enemy_spy_watch_until_ts"), 0.0)
    with HL_LOCK:
        hl.active_attacks.update(loaded_active)
        hl.pending_battle_checks.update(loaded_pending)
        for pid, u in loaded_cds.items():
            if u > hl.impact_cooldown_until_by_pid.get(pid, 0.0):
                hl.impact_cooldown_until_by_pid[pid] = u
        hl.notified_defense_battles.update(loaded_not)
        if spy_until_raw > now_wall and spy_until_raw > hl.enemy_spy_watch_until_ts:
            hl.enemy_spy_watch_until_ts = round(spy_until_raw, 3)
        carried = tuple(r.alert for r in hl.active_attacks.values() if is_attack_alert_active(r.alert, now_ts=now_wall))
    if ctx.last_state is not None:
        fresh_alerts = tuple(
            a
            for a in (ctx.last_state.fleet_alerts or ())
            if not is_hostile_attack_alert(a) or is_attack_alert_active(a, now_ts=now_wall)
        )
        merged_alerts = merge_hostile_attack_alerts(fresh_alerts, carried, fetched_home=False, now_ts=now_wall)
        if merged_alerts != ctx.last_state.fleet_alerts:
            ctx.last_state = replace(ctx.last_state, fleet_alerts=merged_alerts)
