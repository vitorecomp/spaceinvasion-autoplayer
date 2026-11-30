"""Post-impact battle sync queue, defense battle ingestion, and `runtime_events` emission."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import logging
import re

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import HOSTILE_IMPACT_LOCK_SECONDS
from backend.core.model import GameState
from backend.core.redaction import redact_text
from backend.parsing import InboxMessage, classify_battle_report_defender_role
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import BRIDGE_RUNTIME_ERRORS, safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    HostileLifecycleState,
    WatchedAttackRecord,
    alert_details_base,
    arm_impact_cooldowns,
    emit_lifecycle_event,
    hl_rt,
    prune_cooldowns_locked,
    resolve_bridge_now_wall,
)

_LOGGER = logging.getLogger(__name__)
_NOTIFIED_BATTLE_TTL_S: float = 7.0 * 86400.0
_NOTIFIED_BATTLE_MAX: int = 200
_INLINE_COORDS_RE = re.compile(r"\b(\d{1,2}:\d{1,3}:\d{1,2})\b", re.ASCII)


def has_due_hostile_battle_sync(ctx: BridgeContext, *, now_wall: float | None = None) -> bool:
    """Return True when an attack's impact time has passed and its ``battle`` folder check is due."""
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_wall)
    hl = hl_rt(ctx)
    with HL_LOCK:
        prune_cooldowns_locked(hl, eff_now)
        for rec in hl.pending_battle_checks.values():
            if rec.arrival_ts > 0.0 and eff_now >= rec.arrival_ts:
                return True
        for rec in hl.active_attacks.values():
            if rec.arrival_ts > 0.0 and eff_now >= rec.arrival_ts:
                return True
    return False


def _match_pending_attack_locked(
    hl: HostileLifecycleState,
    *,
    def_coords: str,
    attacker_low: str,
) -> WatchedAttackRecord | None:
    for store in (hl.pending_battle_checks, hl.active_attacks):
        for wkey, rec in list(store.items()):
            rec_att = str(rec.alert.attacker or "").strip().lower()
            coord_ok = bool(def_coords and rec.target_coords and def_coords == rec.target_coords)
            att_ok = bool(attacker_low and rec_att and attacker_low == rec_att)
            if coord_ok or att_ok:
                return store.pop(wkey)
        if len(store) == 1:
            return store.pop(next(iter(store.keys())))
    return None


def _resolve_defense_coords(msg: InboxMessage, excl: set[str]) -> str:
    mc = normalize_coords(msg.coords or "")
    if mc and mc in excl:
        return mc
    if excl:
        for cand in _INLINE_COORDS_RE.findall(f"{msg.subject} {msg.body_text}"):
            nc = normalize_coords(cand)
            if nc in excl:
                return nc
    return mc


def _build_landed_battle_event(
    matched: WatchedAttackRecord | None,
    *,
    def_coords: str,
    msg_key: str,
    parsed: Mapping[str, object],
    eff_now: float,
) -> tuple[str, str, dict[str, object]]:
    det: dict[str, object] = alert_details_base(matched) if matched is not None else {"target_coords": def_coords}
    raw_out = str(parsed.get("outcome") or "").strip().lower()
    def_won = raw_out == "loss"
    det.update(
        {
            "outcome": "landed",
            "resolved_ts": round(eff_now, 3),
            "battle_msg_uid": msg_key,
            "battle_id": str(parsed.get("battle_id") or ""),
            "battle_outcome": raw_out,
            "defender_won": def_won,
            "defender_lost_spice": safe_api_int(parsed.get("defender_lost_spice"), 0),
            "attacker_lost_spice": safe_api_int(parsed.get("attacker_lost_spice"), 0),
            "loot_spice_eq": safe_api_float(parsed.get("loot_spice_eq"), 0.0),
            "loot": dict(loot_raw) if isinstance(loot_raw := parsed.get("loot"), Mapping) else {},
        }
    )
    msg_text = f"Hostile attack landed at [{def_coords or '?'}] ({'defended' if def_won else raw_out or 'battle'})"
    return "hostile_alert_resolved", msg_text, det


def _resolve_escape_notifs_from_events(
    ctx: BridgeContext,
    events_to_log: Sequence[tuple[str, str, dict[str, object]]],
    *,
    state: GameState | None,
    reason_text: str,
    eff_now: float,
) -> None:
    from backend.runtime.bridge._notif_autoclose import resolve_hostile_escape_notifications_locked

    resolved_keys = [str(det.get("alert_key") or "") for _, _, det in events_to_log if det.get("alert_key")]
    resolved_coords = [str(det.get("target_coords") or "") for _, _, det in events_to_log if det.get("target_coords")]
    resolve_hostile_escape_notifications_locked(
        ctx,
        state=state,
        resolved_alert_keys=resolved_keys,
        target_coords=resolved_coords,
        reason_text=reason_text,
        now_ts=eff_now,
    )


def record_defense_battle_reports_on_ingest(
    ctx: BridgeContext,
    messages: Sequence[InboxMessage],
    *,
    excl: set[str],
    now_ts: float | None = None,
) -> None:
    """Detect defense battle reports, notify operator phone, and resolve tracked hostile attacks."""
    state = ctx.last_state
    eff_now = resolve_bridge_now_wall(ctx, state, now_ts)
    own_nick = str(state.nickname or "").strip().lower() if state is not None else ""
    coord_to_pid = (
        {nc: int(p.planet_id) for p in state.planets if (nc := normalize_coords(p.coords or ""))}
        if state is not None
        else {}
    )
    to_notify: list[tuple[InboxMessage, str, WatchedAttackRecord | None]] = []
    events_to_log: list[tuple[str, str, dict[str, object]]] = []
    hl = hl_rt(ctx)
    for msg in messages:
        if msg.category != "battle_report":
            continue
        is_def, resolved_dc = classify_battle_report_defender_role(
            msg,
            own_coords=excl,
            own_nick=own_nick,
        )
        if not is_def:
            continue
        parsed = msg.parsed_data if isinstance(msg.parsed_data, Mapping) else {}
        def_coords = resolved_dc or _resolve_defense_coords(msg, excl)
        msg_key = str(msg.msg_uid or f"{def_coords}|{msg.msg_date_text}|{msg.subject}").strip()[:160]
        resolved_key = f"resolved:{msg_key}"[:160]
        attacker_s = redact_text(str(parsed.get("attacker") or ""))[:64]
        matched: WatchedAttackRecord | None = None
        lock_pids: tuple[int, ...] = ()
        should_log_resolved = False
        with HL_LOCK:
            pid = coord_to_pid.get(def_coords, 0)
            matched = _match_pending_attack_locked(hl, def_coords=def_coords, attacker_low=attacker_s.lower())
            until_base = matched.arrival_ts if (matched and matched.arrival_ts > 0.0) else eff_now
            lock_pids = matched.target_pids if (matched and matched.target_pids) else ((pid,) if pid > 0 else ())
            arm_impact_cooldowns(hl, lock_pids, max(until_base, eff_now) + HOSTILE_IMPACT_LOCK_SECONDS, eff_now)
            for k in [
                k0 for k0, ts_v in hl.notified_defense_battles.items() if (eff_now - ts_v) > _NOTIFIED_BATTLE_TTL_S
            ]:
                hl.notified_defense_battles.pop(k, None)
            if resolved_key and resolved_key not in hl.notified_defense_battles:
                hl.notified_defense_battles[resolved_key] = round(eff_now, 3)
                if len(hl.notified_defense_battles) > _NOTIFIED_BATTLE_MAX:
                    hl.notified_defense_battles.pop(
                        min(hl.notified_defense_battles, key=hl.notified_defense_battles.__getitem__), None
                    )
                should_log_resolved = True
        to_notify.append((msg, def_coords, matched))
        if should_log_resolved and (matched is not None or msg_key):
            events_to_log.append(
                _build_landed_battle_event(
                    matched,
                    def_coords=def_coords,
                    msg_key=msg_key,
                    parsed=parsed,
                    eff_now=eff_now,
                )
            )
            from backend.runtime.bridge._escape_recall import mark_escape_attack_landed

            mark_escape_attack_landed(
                ctx,
                alert_key=matched.key if matched is not None else "",
                planet_ids=lock_pids,
                now_ts=eff_now,
            )
    for kind, msg_s, det in events_to_log:
        emit_lifecycle_event(ctx, kind, msg_s, det, eff_now=eff_now)
    if events_to_log:
        _resolve_escape_notifs_from_events(
            ctx,
            events_to_log,
            state=state,
            reason_text="Hostile attack landed",
            eff_now=eff_now,
        )
    if to_notify:
        from backend.runtime.bridge._operator_alerts_battle import notify_defense_battle_report

        for msg_obj, d_coords, matched_atk in to_notify:
            try:
                notify_defense_battle_report(
                    ctx,
                    msg=msg_obj,
                    defense_coords=d_coords,
                    state=state,
                    now_ts=eff_now,
                    matched_attack=matched_atk,
                )
            except BRIDGE_RUNTIME_ERRORS:
                _LOGGER.warning("Failed to dispatch defense battle phone alert", exc_info=True)


def finalize_pending_battle_sync(ctx: BridgeContext, *, opened_battle: bool, now_ts: float | None = None) -> None:
    """Resolve remaining post-impact checks as ``recalled`` once ``battle`` folder has been checked."""
    if not opened_battle:
        return
    eff_now = resolve_bridge_now_wall(ctx, ctx.last_state, now_ts)
    hl = hl_rt(ctx)
    events_to_log: list[tuple[str, str, dict[str, object]]] = []
    with HL_LOCK:
        for wkey, rec in list(hl.pending_battle_checks.items()):
            if rec.arrival_ts > 0.0 and eff_now < rec.arrival_ts:
                continue
            hl.pending_battle_checks.pop(wkey)
            det = alert_details_base(rec)
            det.update({"outcome": "recalled", "resolved_ts": round(eff_now, 3)})
            events_to_log.append(
                (
                    "hostile_alert_resolved",
                    f"Hostile attack recalled (no battle report after impact) -> [{rec.target_coords or '?'}]",
                    det,
                )
            )
    for kind, msg_s, det in events_to_log:
        emit_lifecycle_event(ctx, kind, msg_s, det, eff_now=eff_now)
    if events_to_log:
        _resolve_escape_notifs_from_events(
            ctx,
            events_to_log,
            state=ctx.last_state,
            reason_text="Hostile attack recalled (no battle report after impact)",
            eff_now=eff_now,
        )
