"""Hostile enemy fleet phone alert state machine, formatting, and gate last-look line."""

from __future__ import annotations

import time

from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import alert_watch_key, is_enemy_spy_alert, is_harmless_enemy_alert
from backend.core.model import FleetAlert, GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._hostile_unseen_ttl import collect_expired_unseen_step, is_alert_expired_unseen
from backend.runtime.bridge._operator_alerts_hostile_mode import (
    format_alert_header_parts,
    format_berlin_clock,
    format_planned_escape_clause,
    hydrate_hostile_alert_state,
    resolve_operator_alert_hostile_mode,
    step_attack_alert_landed,
)
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_utc_time,
    resolve_alert_universe_label,
    serialize_alert_runtime_state,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

ENEMY_SPY_ALERT_COOLDOWN_SECONDS: float = 6.0 * 3600.0
_SPY_RETENTION_SECONDS: float = 24.0 * 3600.0


def format_gate_last_look_line(last_home_check_ts: float | None) -> str:
    """Return the plain-text attack-check timestamp line for open-gate reminders."""
    clock_str = format_berlin_clock(last_home_check_ts)
    if clock_str:
        return f"Last look for attacks: {clock_str}"
    return "Last look for attacks: never"


def _spy_rate_limit_key(alert: FleetAlert) -> str:
    attacker_s = str(alert.attacker or "").strip().lower()
    if not attacker_s and alert.attacker_id is not None:
        attacker_s = f"id:{int(alert.attacker_id)}"
    planet_k = normalize_coords(str(alert.target_coords or "")) or str(alert.target_name or "").strip().lower()
    return f"{attacker_s or 'unknown'}|{planet_k or 'unknown'}"


def build_hostile_fleet_alert_text(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    phase: str,
    eff_now: float,
    uni_label: str,
    utc_str: str,
) -> tuple[str, str]:
    """Build operator phone-alert `(title, body)` for one enemy ``ATTACK``, ``SPY``, or harmless non-attack row."""
    mission, who_txt, planet_txt, arrival_txt, ships_txt = format_alert_header_parts(ctx, state, alert, eff_now=eff_now)

    if is_enemy_spy_alert(alert):
        title = "SpaceInvasion enemy SPY detected"
        body = (
            f"Enemy SPY by {who_txt} targeting {planet_txt} — mission {mission}, "
            f"arrival {arrival_txt}, ships: {ships_txt}. No escape dispatched. ({uni_label}, {utc_str})"
        )
        return title, body

    prefix = "Reminder: enemy" if phase == "reminder" else "Enemy"
    if is_harmless_enemy_alert(alert):
        title = f"SpaceInvasion enemy {mission} detected" + (" (reminder)" if phase == "reminder" else "")
        body = (
            f"{prefix} {mission} by {who_txt} targeting {planet_txt} — arrival {arrival_txt}, "
            f"ships: {ships_txt}. No escape dispatched. ({uni_label}, {utc_str})"
        )
        return title, body

    esc_clause = format_planned_escape_clause(ctx, state, alert, eff_now=eff_now)
    title = f"HOSTILE {mission} on SpaceInvasion" + (" (reminder)" if phase == "reminder" else "")
    body = (
        f"{prefix} {mission} by {who_txt} targeting {planet_txt} — arrival {arrival_txt}, "
        f"ships: {ships_txt}; {esc_clause}. ({uni_label}, {utc_str})"
    )
    return title, body


def _is_alert_relevant_enemy(alert: FleetAlert) -> bool:
    return bool(alert.hostile) or is_harmless_enemy_alert(alert) or str(alert.source or "").strip().lower() == "fadata"


def _step_attack_alert_all(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    wkey: str,
    alert: FleetAlert,
    *,
    state: GameState | None,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    prev_ent = rt.hostile_alerts.get(wkey)
    if prev_ent is None:
        if not configured:
            return False
        rt.hostile_alerts[wkey] = {
            "started_ts": round(eff_now, 3),
            "last_alert_ts": round(eff_now, 3),
            "reminders_sent": 0,
            "urgent_alerted": False,
        }
        outgoing.append(
            build_hostile_fleet_alert_text(
                ctx, state, alert, phase="detected", eff_now=eff_now, uni_label=uni_label, utc_str=utc_str
            )
        )
        return True
    if configured and repeat_min > 0:
        last_ts = safe_api_float(prev_ent.get("last_alert_ts"), safe_api_float(prev_ent.get("started_ts"), eff_now))
        if (eff_now - last_ts) >= (repeat_min * 60.0):
            prev_ent["last_alert_ts"] = round(eff_now, 3)
            prev_ent["reminders_sent"] = max(0, safe_api_int(prev_ent.get("reminders_sent"), 0)) + 1
            outgoing.append(
                build_hostile_fleet_alert_text(
                    ctx, state, alert, phase="reminder", eff_now=eff_now, uni_label=uni_label, utc_str=utc_str
                )
            )
            return True
    return False


def _step_enemy_spy_alerts(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    spy_alerts: list[FleetAlert],
    *,
    state: GameState | None,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    changed = False
    for spy_alert in spy_alerts:
        skey = _spy_rate_limit_key(spy_alert)
        prev_spy = rt.spy_alert_sent_ts.get(skey)
        if prev_spy is None or (eff_now - prev_spy) >= ENEMY_SPY_ALERT_COOLDOWN_SECONDS:
            rt.spy_alert_sent_ts[skey] = round(eff_now, 3)
            outgoing.append(
                build_hostile_fleet_alert_text(
                    ctx, state, spy_alert, phase="detected", eff_now=eff_now, uni_label=uni_label, utc_str=utc_str
                )
            )
            changed = True
    return changed


def _step_attack_map(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    attack_by_key: dict[str, FleetAlert],
    *,
    mode: str,
    state: GameState | None,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    if mode == "off":
        return False
    changed = False
    for wkey, alert in attack_by_key.items():
        step_fn = step_attack_alert_landed if mode == "landed" else None
        if step_fn is not None:
            changed = (
                step_fn(
                    ctx,
                    rt.hostile_alerts,
                    wkey,
                    alert,
                    state=state,
                    configured=configured,
                    eff_now=eff_now,
                    uni_label=uni_label,
                    utc_str=utc_str,
                    outgoing=outgoing,
                )
                or changed
            )
            continue
        changed = (
            _step_attack_alert_all(
                ctx,
                rt,
                wkey,
                alert,
                state=state,
                configured=configured,
                repeat_min=repeat_min,
                eff_now=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
                outgoing=outgoing,
            )
            or changed
        )
    return changed


def step_hostile_fleet_alerts(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    state: GameState | None,
    configured: bool,
    repeat_min: int,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    """Advance enemy ATTACK/SPY phone-alert state machine under ``rt.lock``."""
    changed = False
    for spy_k, sent_ts in list(rt.spy_alert_sent_ts.items()):
        age = eff_now - safe_api_float(sent_ts, 0.0)
        if age < 0.0 or age >= _SPY_RETENTION_SECONDS:
            rt.spy_alert_sent_ts.pop(spy_k, None)
            changed = True

    mode = resolve_operator_alert_hostile_mode(ctx.strategy_config)
    ttl_now: float | None = eff_now if (rt.clock is not None or abs(eff_now - time.time()) > 5.0) else None
    state, ttl_changed = collect_expired_unseen_step(
        ctx,
        state=state,
        ttl_now=ttl_now,
        configured=configured,
        mode=mode,
        eff_now=eff_now,
        uni_label=uni_label,
        utc_str=utc_str,
        outgoing=outgoing,
    )
    if ttl_changed:
        changed = True

    alerts = [
        a
        for a in (state.fleet_alerts if state is not None else ())
        if _is_alert_relevant_enemy(a) and not is_alert_expired_unseen(ctx, a)
    ]
    attack_by_key: dict[str, FleetAlert] = {}
    spy_alerts: list[FleetAlert] = []
    for alert in alerts:
        if is_enemy_spy_alert(alert):
            spy_alerts.append(alert)
        else:
            attack_by_key.setdefault(alert_watch_key(alert), alert)

    for prev_k in list(rt.hostile_alerts.keys()):
        if prev_k not in attack_by_key:
            rt.hostile_alerts.pop(prev_k, None)
            changed = True

    changed = (
        _step_attack_map(
            ctx,
            rt,
            attack_by_key,
            mode=mode,
            state=state,
            configured=configured,
            repeat_min=repeat_min,
            eff_now=eff_now,
            uni_label=uni_label,
            utc_str=utc_str,
            outgoing=outgoing,
        )
        or changed
    )

    if mode == "all" and configured:
        changed = (
            _step_enemy_spy_alerts(
                ctx,
                rt,
                spy_alerts,
                state=state,
                eff_now=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
                outgoing=outgoing,
            )
            or changed
        )

    return changed


def collect_hostile_fleet_alert_updates(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    *,
    state: GameState | None,
    eff_now: float,
) -> tuple[dict[str, object] | None, list[tuple[str, str]]]:
    """Run one locked hostile-alert evaluation step and return ``(persist_snapshot, outgoing)``."""
    repeat_min = max(0, safe_api_int(ctx.strategy_config.operator_alert_repeat_minutes, 30))
    uni_label, utc_str = resolve_alert_universe_label(ctx), format_alert_utc_time(eff_now)
    skip_db_persist = is_universe_mismatch_blocked(ctx) or bool(ctx.bot_control.get("universe_mismatch_blocked"))
    outgoing: list[tuple[str, str]] = []
    persist_snapshot: dict[str, object] | None = None
    with rt.lock:
        if ctx.last_home_check_ts is not None:
            rt.last_home_check_ts = round(float(ctx.last_home_check_ts), 3)
        changed = step_hostile_fleet_alerts(
            ctx,
            rt,
            state=state,
            configured=True,
            repeat_min=repeat_min,
            eff_now=eff_now,
            uni_label=uni_label,
            utc_str=utc_str,
            outgoing=outgoing,
        )
        if changed and not skip_db_persist:
            persist_snapshot = serialize_alert_runtime_state(rt)
            rt.has_persisted_state = True
    return persist_snapshot, outgoing


__all__ = [
    "ENEMY_SPY_ALERT_COOLDOWN_SECONDS",
    "build_hostile_fleet_alert_text",
    "collect_hostile_fleet_alert_updates",
    "format_gate_last_look_line",
    "hydrate_hostile_alert_state",
    "step_hostile_fleet_alerts",
]
