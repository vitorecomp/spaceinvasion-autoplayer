"""Hostile phone alert mode resolution and <5m unescaped-attack detection helpers."""

from __future__ import annotations

from collections.abc import Mapping
from datetime import datetime
import math

from backend.combat.cargo import plan_escape_flight
from backend.core.config import StrategyConfig
from backend.core.coords import normalize_coords
from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    alert_watch_key,
    escape_trigger_info,
    extract_escape_resource_weights,
    is_attack_alert_active,
    is_harmless_enemy_alert,
    normalize_alert_mission,
    pick_escape_destination,
    resolve_alert_target_planets,
    resolve_hostile_locked_planet_ids,
)
from backend.core.model import FleetAlert, GameState, PlanetState, count_in_flight_fleets_for_planet
from backend.core.redaction import redact_text
from backend.core.settings.schema import VALID_OPERATOR_ALERT_HOSTILE_MODES
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._ledgers_fleet import get_fleet_slot_cooldowns, max_fleet_slots_for_planet
from backend.runtime.bridge._operator_alerts_speed_bonus import _berlin_tz
from backend.runtime.bridge._operator_alerts_text import AlertRuntimeState, format_alert_duration_hm

HOSTILE_ALERT_URGENT_LEAD_SECONDS: float = 300.0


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


def format_planned_escape_clause(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    eff_now: float,
) -> str:
    """Format the planned-escape status clause for ``all`` mode hostile alerts."""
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


def resolve_operator_alert_hostile_mode(cfg: StrategyConfig | None) -> str:
    """Return normalized ``operator_alert_hostile_mode`` (``all`` | ``landed`` | ``off``)."""
    raw_val = cfg.operator_alert_hostile_mode if cfg is not None else "landed"
    raw = str(raw_val or "landed").strip().lower()
    return raw if raw in VALID_OPERATOR_ALERT_HOSTILE_MODES else "landed"


def format_berlin_clock(ts_val: float | None) -> str | None:
    """Format a UNIX epoch timestamp in ``Europe/Berlin`` for hostile alerts."""
    if ts_val is None or not math.isfinite(ts_val) or ts_val <= 0.0:
        return None
    try:
        return datetime.fromtimestamp(ts_val, tz=_berlin_tz()).strftime("%Y-%m-%d %H:%M:%S Europe/Berlin")
    except (OSError, OverflowError, ValueError):
        return None


def resolve_alert_planet(state: GameState | None, alert: FleetAlert) -> PlanetState | None:
    """Match an inbound fleet alert to the defended ``PlanetState`` by normalized coordinates."""
    if state is None or not state.planets:
        return None
    nc = normalize_coords(str(alert.target_coords or "").strip())
    if nc:
        return next((p for p in state.planets if normalize_coords(str(p.coords or "")) == nc), None)
    return None


def _format_target_planet_label(ctx: BridgeContext, state: GameState | None, alert: FleetAlert) -> str:
    planet = resolve_alert_planet(state, alert)
    coords = normalize_coords(str(alert.target_coords or "")) or (normalize_coords(planet.coords) if planet else "")
    name = (
        (ctx.custom_planet_names.get(str(planet.planet_id), "") or str(planet.name or "")) if planet is not None else ""
    ) or str(alert.target_name or "").strip()
    name_clean = redact_text(name)[:48]
    if name_clean and coords:
        return f"{name_clean} [{coords}]"
    return f"[{coords}]" if coords else (name_clean or "unknown planet")


def _format_arrival_clock(alert: FleetAlert, *, eff_now: float) -> str:
    rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
    arr_ts = alert.arrival_ts
    if arr_ts is None or not math.isfinite(arr_ts) or arr_ts <= 0.0:
        arr_ts = (eff_now + rem_s) if (rem_s is not None and math.isfinite(rem_s)) else None
    clock_str = format_berlin_clock(arr_ts)
    if clock_str and rem_s is not None:
        return f"{clock_str} (in {format_alert_duration_hm(rem_s)})"
    if clock_str:
        return clock_str
    return f"in {format_alert_duration_hm(rem_s)}" if rem_s is not None else "unknown"


def format_alert_header_parts(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    eff_now: float,
) -> tuple[str, str, str, str, str]:
    """Return ``(mission, who_txt, planet_txt, arrival_txt, ships_txt)`` for a hostile alert."""
    mission = normalize_alert_mission(alert.mission)
    attacker = redact_text(str(alert.attacker or "").strip())[:48]
    if not attacker:
        attacker = f"player #{int(alert.attacker_id)}" if alert.attacker_id is not None else "unknown attacker"
    elif alert.attacker_id is not None:
        attacker = f"{attacker} (#{int(alert.attacker_id)})"
    origin_c = normalize_coords(str(alert.origin_coords or ""))
    who_txt = f"{attacker} from [{origin_c}]" if origin_c else attacker
    planet_txt = _format_target_planet_label(ctx, state, alert)
    arrival_txt = _format_arrival_clock(alert, eff_now=eff_now)
    ships_txt = redact_text(str(alert.ships_detail or "").strip())[:160] or "unknown"
    return mission, who_txt, planet_txt, arrival_txt, ships_txt


def _active_block_escape_reason(ctx: BridgeContext) -> str | None:
    if bool(ctx.bot_control.get("captcha_blocked")):
        return "bot paused on CAPTCHA gate"
    if bool(ctx.bot_control.get("login_blocked")):
        return "bot paused on login gate"
    if bool(ctx.bot_control.get("universe_mismatch_blocked")):
        return "bot paused on universe mismatch"
    if bool(ctx.bot_control.get("paused")):
        return "bot paused by operator"
    return None


def build_unescaped_attack_reason(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    eff_now: float,
) -> str | None:
    """Return non-empty reason when an active attack has <5m left and P0 escape could not launch."""
    if not is_attack_alert_active(alert, now_ts=eff_now):
        return None
    rem_s = alert_remaining_seconds(alert, now_ts=eff_now)
    if rem_s is None or rem_s <= 0.0 or rem_s >= HOSTILE_ALERT_URGENT_LEAD_SECONDS:
        return None
    cfg = ctx.strategy_config
    if state is None:
        return "escape disabled (allow_fleetsave=false)" if not bool(cfg.allow_fleetsave) else None
    locked = resolve_hostile_locked_planet_ids(state, now_ts=eff_now)
    weights = extract_escape_resource_weights(state)
    cooldowns = get_fleet_slot_cooldowns(ctx)
    block_reason = _active_block_escape_reason(ctx)
    for target_p in resolve_alert_target_planets(state, alert):
        dest_c = pick_escape_destination(state, target_p, exclude_pids=locked)
        esc = plan_escape_flight(
            target_p,
            target_coords=dest_c,
            fuel_reserve_spice=cfg.fleet_save_fuel_reserve_spice,
            resource_weights=weights,
        )
        if esc.total_capacity <= 0:
            continue
        if not bool(cfg.allow_fleetsave):
            return "escape disabled (allow_fleetsave=false)"
        if not esc.feasible:
            return f"escape blocked ({esc.reason})"
        used_slots = count_in_flight_fleets_for_planet(state, target_p)
        max_slots = max_fleet_slots_for_planet(ctx, target_p)
        if used_slots >= max_slots:
            return f"all fleet slots full ({used_slots}/{max_slots})"
        if cooldowns.get(str(int(target_p.planet_id)), 0.0) > 0.0:
            return "fleet slots on cooldown"
        if block_reason is not None:
            return block_reason
        return "P0 escape not launched with docked ships still exposed"
    return None


def build_urgent_unescaped_alert_text(
    ctx: BridgeContext,
    state: GameState | None,
    alert: FleetAlert,
    *,
    escape_reason: str,
    eff_now: float,
    uni_label: str,
    utc_str: str,
) -> tuple[str, str]:
    """Format the one-shot <5m urgent phone alert when a P0 escape could not launch."""
    mission, who_txt, planet_txt, arrival_txt, ships_txt = format_alert_header_parts(ctx, state, alert, eff_now=eff_now)
    title = f"URGENT HOSTILE {mission} (<5m, no escape) on SpaceInvasion"
    body = (
        f"Unescaped enemy {mission} by {who_txt} targeting {planet_txt} — arrival {arrival_txt}, "
        f"ships: {ships_txt}; {escape_reason}. ({uni_label}, {utc_str})"
    )
    return title, body


def step_attack_alert_landed(
    ctx: BridgeContext,
    hostile_alerts: dict[str, dict[str, object]],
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
    """Advance ``landed`` mode tracking for one non-harmless inbound attack; fire once if <5m unescaped."""
    if is_harmless_enemy_alert(alert) or not configured:
        return False
    changed = False
    ent = hostile_alerts.get(wkey)
    if ent is None:
        ent = {
            "started_ts": round(eff_now, 3),
            "last_alert_ts": round(eff_now, 3),
            "reminders_sent": 0,
            "urgent_alerted": False,
        }
        hostile_alerts[wkey] = ent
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


__all__ = [
    "HOSTILE_ALERT_URGENT_LEAD_SECONDS",
    "build_unescaped_attack_reason",
    "build_urgent_unescaped_alert_text",
    "format_alert_header_parts",
    "format_berlin_clock",
    "format_planned_escape_clause",
    "hydrate_hostile_alert_state",
    "resolve_alert_planet",
    "resolve_operator_alert_hostile_mode",
    "step_attack_alert_landed",
]
