"""Hostile enemy fleet phone alert state machine, formatting, and gate last-look line."""

from __future__ import annotations

from collections.abc import Mapping
import math

from backend.combat.cargo import plan_escape_flight
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    alert_watch_key,
    escape_trigger_info,
    extract_escape_resource_weights,
    is_enemy_spy_alert,
    is_harmless_enemy_alert,
    pick_escape_destination,
    resolve_hostile_locked_planet_ids,
)
from backend.core.model import FleetAlert, GameState
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._operator_alerts_hostile_mode import (
    build_unescaped_attack_reason,
    build_urgent_unescaped_alert_text,
    format_alert_header_parts,
    format_berlin_clock,
    resolve_alert_planet,
    resolve_operator_alert_hostile_mode,
)
from backend.runtime.bridge._operator_alerts_text import (
    AlertRuntimeState,
    format_alert_duration_hm,
    format_alert_utc_time,
    resolve_alert_universe_label,
    serialize_alert_runtime_state,
)
from backend.runtime.bridge.universe_guard import is_universe_mismatch_blocked

ENEMY_SPY_ALERT_COOLDOWN_SECONDS: float = 6.0 * 3600.0
_SPY_RETENTION_SECONDS: float = 24.0 * 3600.0


def hydrate_hostile_alert_state(ctx: BridgeContext, rt: AlertRuntimeState, raw: Mapping[str, object]) -> None:
    """Restore hostile-alert ledgers, spy cooldowns, and ``last_home_check_ts`` into ``rt`` and ``ctx``."""
    raw_h = raw.get("hostile_alerts")
    h_out: dict[str, dict[str, object]] = {}
    if isinstance(raw_h, Mapping):
        for raw_k, raw_v in raw_h.items():
            key_s = str(raw_k or "").strip()[:160]
            if not key_s or not isinstance(raw_v, Mapping):
                continue
            started_ts = safe_api_float(raw_v.get("started_ts"), 0.0)
            if started_ts <= 0.0:
                continue
            last_ts = safe_api_float(raw_v.get("last_alert_ts"), started_ts)
            h_out[key_s] = {
                "started_ts": round(started_ts, 3),
                "last_alert_ts": round(max(started_ts, last_ts), 3),
                "reminders_sent": max(0, safe_api_int(raw_v.get("reminders_sent"), 0)),
                "urgent_alerted": bool(raw_v.get("urgent_alerted", False)),
            }
    rt.hostile_alerts = h_out
    raw_s = raw.get("spy_alert_sent_ts")
    s_out: dict[str, float] = {}
    if isinstance(raw_s, Mapping):
        for raw_k, raw_v in raw_s.items():
            key_s = str(raw_k or "").strip()[:160]
            ts_v = safe_api_float(raw_v, 0.0)
            if key_s and ts_v > 0.0:
                s_out[key_s] = round(ts_v, 3)
    rt.spy_alert_sent_ts = s_out
    saved_lhc = safe_api_float(raw.get("last_home_check_ts"), 0.0)
    rt.last_home_check_ts = round(saved_lhc, 3) if saved_lhc > 0.0 else None
    if ctx.last_home_check_ts is None and rt.last_home_check_ts is not None:
        ctx.last_home_check_ts = rt.last_home_check_ts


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


def _format_planned_escape_clause(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    eff_now: float,
) -> str:
    cfg = ctx.strategy_config
    if not bool(cfg.allow_fleetsave):
        return "escape disabled (allow_fleetsave=false)"
    wkey = alert_watch_key(alert)
    raw_first = ctx.hostile_watch_first_rem.get(wkey)
    first_rem = (
        float(raw_first)
        if isinstance(raw_first, (int, float)) and not isinstance(raw_first, bool) and math.isfinite(raw_first)
        else None
    )
    launch_now, _rem_s, planned_ts = escape_trigger_info(alert, now_ts=eff_now, first_seen_remaining_s=first_rem)
    target_p = resolve_alert_planet(state, alert)
    if state is not None and target_p is not None:
        locked = resolve_hostile_locked_planet_ids(state, now_ts=eff_now)
        dest_c = pick_escape_destination(state, target_p, exclude_pids=locked)
        esc = plan_escape_flight(
            target_p,
            target_coords=dest_c,
            fuel_reserve_spice=cfg.fleet_save_fuel_reserve_spice,
            resource_weights=extract_escape_resource_weights(state),
        )
        if not esc.feasible:
            return f"escape blocked ({esc.reason})"
    clk = format_berlin_clock(planned_ts)
    if launch_now:
        return f"escape planned: immediate ({clk})" if clk else "escape planned: immediate"
    if planned_ts is not None and clk:
        lead_txt = format_alert_duration_hm(max(0.0, planned_ts - eff_now))
        return f"escape planned at {clk} (in {lead_txt}, arrival - 20m)"
    return "escape planned at arrival - 20m"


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

    esc_clause = _format_planned_escape_clause(ctx, state, alert, eff_now=eff_now)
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


def _step_attack_alert_landed(
    ctx: BridgeContext,
    rt: AlertRuntimeState,
    wkey: str,
    alert: FleetAlert,
    *,
    state: GameState | None,
    configured: bool,
    eff_now: float,
    uni_label: str,
    utc_str: str,
    outgoing: list[tuple[str, str]],
) -> bool:
    if is_harmless_enemy_alert(alert) or not configured:
        return False
    changed = False
    ent = rt.hostile_alerts.get(wkey)
    if ent is None:
        ent = {
            "started_ts": round(eff_now, 3),
            "last_alert_ts": round(eff_now, 3),
            "reminders_sent": 0,
            "urgent_alerted": False,
        }
        rt.hostile_alerts[wkey] = ent
        changed = True
    if not bool(ent.get("urgent_alerted")):
        unescaped_reason = build_unescaped_attack_reason(ctx, state, alert, eff_now=eff_now)
        if unescaped_reason is not None:
            ent["urgent_alerted"] = True
            ent["last_alert_ts"] = round(eff_now, 3)
            outgoing.append(
                build_urgent_unescaped_alert_text(
                    ctx,
                    state,
                    alert,
                    escape_reason=unescaped_reason,
                    eff_now=eff_now,
                    uni_label=uni_label,
                    utc_str=utc_str,
                )
            )
            changed = True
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

    alerts = [a for a in (state.fleet_alerts if state is not None else ()) if _is_alert_relevant_enemy(a)]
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

    mode = resolve_operator_alert_hostile_mode(ctx.strategy_config)
    for wkey, alert in attack_by_key.items():
        if mode == "off":
            continue
        if mode == "landed":
            if _step_attack_alert_landed(
                ctx,
                rt,
                wkey,
                alert,
                state=state,
                configured=configured,
                eff_now=eff_now,
                uni_label=uni_label,
                utc_str=utc_str,
                outgoing=outgoing,
            ):
                changed = True
            continue
        if _step_attack_alert_all(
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
        ):
            changed = True

    if mode == "all" and configured:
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
