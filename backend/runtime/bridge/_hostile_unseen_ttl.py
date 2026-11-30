"""Unseen-TTL expiry helpers for untimed hostile attack alerts (`alert-ttl`)."""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
from dataclasses import replace

from backend.core.coercion import coerce_finite_float
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import alert_watch_key, is_hostile_attack_alert
from backend.core.model import FleetAlert, GameState
from backend.core.redaction import redact_text
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._hostile_lifecycle import (
    HL_LOCK,
    UNTIMED_ALERT_UNSEEN_TTL_SECONDS,
    HostileLifecycleState,
    WatchedAttackRecord,
    alert_details_base,
    emit_lifecycle_event,
    hl_rt,
    resolve_seconds_since_last_valid_home_observation,
    resolve_unseen_ttl_now,
)
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_duration_hm,
    format_alert_utc_time,
    resolve_alert_universe_label,
)

_EXPIRED_UNSEEN_RETENTION_S: float = 7.0 * 86400.0


def is_untimed_attack_alert(alert: FleetAlert, *, arrival_ts: float = 0.0) -> bool:
    """Return True when a hostile attack alert lacks both arrival timestamp and remaining countdown."""
    if not is_hostile_attack_alert(alert):
        return False
    arr = coerce_finite_float(arrival_ts if arrival_ts > 0.0 else alert.arrival_ts, 0.0)
    return arr <= 0.0 and alert.remaining_seconds is None


def unseen_reference_ts(rec: WatchedAttackRecord) -> float:
    """Return last valid home observation timestamp (falling back to first_seen_ts)."""
    return rec.last_seen_ts if rec.last_seen_ts > 0.0 else rec.first_seen_ts


def record_expired_unseen_locked(
    hl: HostileLifecycleState,
    rec: WatchedAttackRecord,
    *,
    eff_now: float,
) -> tuple[WatchedAttackRecord, float, bool]:
    """Mark an expired untimed alert unseen-suppressed and claim one-shot phone notification under ``HL_LOCK``."""
    ref_ts = unseen_reference_ts(rec)
    unseen_s = round(max(0.0, eff_now - ref_ts) if ref_ts > 0.0 else UNTIMED_ALERT_UNSEEN_TTL_SECONDS, 3)
    hl.expired_unseen_keys[rec.key] = round(eff_now, 3)
    dedupe_k = f"{rec.key}|{int(round(max(0.0, ref_ts)))}"
    should_notify = dedupe_k not in hl.notified_expired_unseen
    if should_notify:
        hl.notified_expired_unseen[dedupe_k] = round(eff_now, 3)
    return rec, unseen_s, should_notify


def prune_expired_unseen_locked(
    hl: HostileLifecycleState, eff_now: float
) -> list[tuple[WatchedAttackRecord, float, bool]]:
    """Drop untimed active alerts whose valid home observation age reached ``UNTIMED_ALERT_UNSEEN_TTL_SECONDS``."""
    for d in (hl.expired_unseen_keys, hl.notified_expired_unseen):
        for old_k in [k for k, ts_v in d.items() if (eff_now - ts_v) > _EXPIRED_UNSEEN_RETENTION_S]:
            d.pop(old_k, None)
    expired: list[tuple[WatchedAttackRecord, float, bool]] = []
    for wkey in list(hl.active_attacks):
        rec = hl.active_attacks[wkey]
        if not is_untimed_attack_alert(rec.alert, arrival_ts=rec.arrival_ts):
            continue
        ref_ts = unseen_reference_ts(rec)
        if ref_ts <= 0.0 or (eff_now - ref_ts) >= UNTIMED_ALERT_UNSEEN_TTL_SECONDS:
            hl.active_attacks.pop(wkey, None)
            expired.append(record_expired_unseen_locked(hl, rec, eff_now=eff_now))
    return expired


def build_expired_unseen_alert_text(
    ctx: BridgeContext,
    *,
    rec: WatchedAttackRecord,
    unseen_seconds: float,
    eff_now: float,
    uni_label: str,
    utc_str: str,
) -> tuple[str, str]:
    """Build operator phone-alert `(title, body)` when an untimed attack alert expires unseen."""
    tc = rec.target_coords or normalize_coords(str(rec.alert.target_coords or "")) or "?"
    who_txt = redact_text(str(rec.alert.attacker or "").strip() or "unknown attacker")[:48]
    unseen_lbl = format_alert_duration_hm(unseen_seconds)
    last_home_s = resolve_seconds_since_last_valid_home_observation(ctx, now_ts=eff_now)
    home_note = (
        f"{int(round(last_home_s))}s since last valid home read"
        if last_home_s is not None
        else "no valid home read yet"
    )
    title = f"Untimed hostile alert expired unseen -> [{tc}]"
    body = (
        f"Untimed attack by {who_txt} -> [{tc}] not re-observed on a valid home read for {unseen_lbl} ({home_note}). "
        f"Alert dropped and planet lock released; check if attack cleared or home validator failed. ({uni_label}, {utc_str})"
    )
    return title, body


def notify_expired_unseen_hostile_alerts(
    ctx: BridgeContext,
    expired_recs: Sequence[tuple[WatchedAttackRecord, float]],
    *,
    now_ts: float | None = None,
) -> int:
    """Dispatch once-per-expiration webhook alerts for dropped unseen untimed hostile attacks."""
    from backend.runtime.bridge._operator_alerts_hostile_mode import resolve_operator_alert_hostile_mode

    if not expired_recs or resolve_operator_alert_hostile_mode(ctx.strategy_config) != "all":
        return 0
    from backend.runtime.bridge.operator_alerts import dispatch_scoped_updates

    def _collect(_rt: AlertRuntimeState, eff_now: float) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
        uni_label, utc_str = resolve_alert_universe_label(ctx), format_alert_utc_time(eff_now)
        msgs = [
            build_expired_unseen_alert_text(
                ctx, rec=rec, unseen_seconds=unseen_s, eff_now=eff_now, uni_label=uni_label, utc_str=utc_str
            )
            for rec, unseen_s in expired_recs
        ]
        return None, msgs

    return dispatch_scoped_updates(ctx, _collect, now_ts=now_ts)


def finalize_expired_unseen_effects(
    ctx: BridgeContext,
    expired: Sequence[tuple[WatchedAttackRecord, float, bool]],
    *,
    eff_now: float,
    expired_keys: AbstractSet[str] = frozenset(),
    dispatch_phone: bool = True,
) -> list[tuple[WatchedAttackRecord, float]]:
    """Strip expired untimed alerts from ``ctx.last_state``, log resolved events, and notify phone once."""
    drop_keys = set(expired_keys) | {rec.key for rec, _, _ in expired}
    cur_st = ctx.last_state
    if cur_st is not None and drop_keys and cur_st.fleet_alerts:
        kept = tuple(
            a for a in cur_st.fleet_alerts if not (is_untimed_attack_alert(a) and alert_watch_key(a) in drop_keys)
        )
        if kept != cur_st.fleet_alerts:
            ctx.last_state = replace(cur_st, fleet_alerts=kept)
    phone_pending: list[tuple[WatchedAttackRecord, float]] = []
    for rec, unseen_s, should_notify in expired:
        det = alert_details_base(rec)
        det.update(
            {
                "outcome": "expired_unseen",
                "reason": "expired_unseen",
                "resolved_ts": round(eff_now, 3),
                "unseen_seconds": unseen_s,
                "ttl_seconds": int(UNTIMED_ALERT_UNSEEN_TTL_SECONDS),
            }
        )
        mins_lbl = max(1, int(round(unseen_s / 60.0)))
        emit_lifecycle_event(
            ctx,
            "hostile_alert_resolved",
            f"Untimed hostile alert expired ({mins_lbl} min unseen) -> [{rec.target_coords or '?'}]",
            det,
            eff_now=eff_now,
        )
        if should_notify:
            phone_pending.append((rec, unseen_s))
    if drop_keys:
        from backend.runtime.bridge._notif_autoclose import resolve_hostile_escape_notifications_locked

        exp_coords = [rec.target_coords for rec, _, _ in expired if rec.target_coords]
        resolve_hostile_escape_notifications_locked(
            ctx,
            state=ctx.last_state,
            resolved_alert_keys=tuple(sorted(drop_keys)),
            target_coords=exp_coords,
            reason_text="Untimed hostile alert expired unseen",
            now_ts=eff_now,
        )
    if dispatch_phone and phone_pending:
        notify_expired_unseen_hostile_alerts(ctx, phone_pending, now_ts=eff_now)
    return phone_pending


def expire_unseen_untimed_alerts(
    ctx: BridgeContext,
    *,
    state: GameState | None = None,
    now_ts: float | None = None,
    dispatch_phone: bool = True,
) -> list[tuple[WatchedAttackRecord, float]]:
    """Expire stale untimed hostile alerts not re-observed on a valid home read."""
    eff_now = resolve_unseen_ttl_now(ctx, state if state is not None else ctx.last_state, now_ts)
    hl = hl_rt(ctx)
    with HL_LOCK:
        expired = prune_expired_unseen_locked(hl, eff_now)
        suppressed = set(hl.expired_unseen_keys)
    return finalize_expired_unseen_effects(
        ctx, expired, eff_now=eff_now, expired_keys=suppressed, dispatch_phone=dispatch_phone
    )


def is_alert_expired_unseen(ctx: BridgeContext, alert: FleetAlert) -> bool:
    """Return True when an untimed alert was recently dropped as unseen and not yet re-observed."""
    if not is_untimed_attack_alert(alert):
        return False
    hl = hl_rt(ctx)
    wkey = alert_watch_key(alert)
    with HL_LOCK:
        return wkey in hl.expired_unseen_keys


def filter_carried_active_alerts(
    ctx: BridgeContext | None, alerts: Sequence[FleetAlert], *, now_ts: float | None = None
) -> tuple[FleetAlert, ...]:
    """Expire unseen untimed alerts and exclude suppressed expired keys from carry-forward lists."""
    if ctx is None:
        return tuple(alerts)
    expire_unseen_untimed_alerts(ctx, now_ts=now_ts, dispatch_phone=True)
    hl = hl_rt(ctx)
    with HL_LOCK:
        suppressed = set(hl.expired_unseen_keys)
    if not suppressed:
        return tuple(alerts)
    return tuple(a for a in alerts if not (is_untimed_attack_alert(a) and alert_watch_key(a) in suppressed))


def collect_expired_unseen_step(
    ctx: BridgeContext,
    *,
    state: GameState | None,
    ttl_now: float | None,
    configured: bool,
    mode: str,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> tuple[GameState | None, bool]:
    """Expire stale untimed alerts and append expired-unseen webhooks when ``mode == 'all'``."""
    expired_phone = expire_unseen_untimed_alerts(ctx, state=state, now_ts=ttl_now, dispatch_phone=False)
    changed = False
    if expired_phone:
        if configured and mode == "all":
            for rec, unseen_s in expired_phone:
                outgoing.append(
                    build_expired_unseen_alert_text(
                        ctx, rec=rec, unseen_seconds=unseen_s, eff_now=eff_now, uni_label=uni_label, utc_str=utc_str
                    )
                )
            changed = True
        if ctx.last_state is not None:
            state = ctx.last_state
    return state, changed


def has_persisted_hostile_lifecycle_state(ctx: BridgeContext) -> bool:
    """Return True when ``ctx`` holds hostile lifecycle or home-check state worth flushing on close."""
    if ctx.last_home_check_ts is not None:
        return True
    hl = hl_rt(ctx)
    with HL_LOCK:
        return bool(
            hl.active_attacks
            or hl.pending_battle_checks
            or hl.impact_cooldown_until_by_pid
            or hl.expired_unseen_keys
            or hl.notified_expired_unseen
        )


__all__ = [
    "build_expired_unseen_alert_text",
    "collect_expired_unseen_step",
    "expire_unseen_untimed_alerts",
    "filter_carried_active_alerts",
    "finalize_expired_unseen_effects",
    "has_persisted_hostile_lifecycle_state",
    "is_alert_expired_unseen",
    "is_untimed_attack_alert",
    "notify_expired_unseen_hostile_alerts",
    "prune_expired_unseen_locked",
    "record_expired_unseen_locked",
    "unseen_reference_ts",
]
