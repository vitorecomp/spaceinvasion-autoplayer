"""P0 hostile-attack escape and fleet-lock isolation helpers for plan assembly."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.cargo import plan_escape_flight
from backend.core import catalog
from backend.core.coercion import fmt_compact_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.escape_fuel import compute_planet_escape_fuel_floor, estimate_escape_fuel_spice
from backend.core.hostile_alerts import (
    alert_remaining_seconds,
    effective_now_ts,
    extract_escape_resource_weights,
    is_attack_alert_active,
    pick_escape_destination,
    plan_ready_escape_targets,
    planet_has_docked_starbases,
    resolve_alert_target_planets,
    resolve_hostile_locked_planet_ids,
    resolve_starbase_hub_planet_id,
)
from backend.core.model import FleetAlert, GameState, PlanetState, Resources
from backend.planner._escape_recall import plan_escape_recall_actions
from backend.planner._standing_save import plan_standing_starbase_save_actions
from backend.planner.heuristics._common import _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._types import PlannedAction

_HOSTILE_LOCKED_FLEET_KINDS: frozenset[str] = frozenset(
    {"ATTACK", "ALIEN_ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION", "COLONIZE", "EXPEDITION", "TRANSFER"}
)


def _build_planet_hostile_escape_action(
    state: GameState,
    cfg: StrategyConfig,
    target_planet: PlanetState,
    primary_alert: FleetAlert,
    launch_now: bool,
    *,
    eff_now: float,
    locked_pids: frozenset[int] | set[int],
    weights: Mapping[str, float] | None,
    outbound_escape_origins: set[str],
) -> PlannedAction | None:
    if not launch_now:
        t_norm = normalize_coords(str(target_planet.coords or ""))
        if t_norm and t_norm in outbound_escape_origins:
            launch_now = True
    dest_coords = pick_escape_destination(state, target_planet, exclude_pids=locked_pids)
    docked_mobile = {
        k_s: qty
        for raw_k, raw_v in (target_planet.ships or {}).items()
        if (k_s := catalog.safe_key(raw_k).strip().lower()) != "s9"
        and (qty := catalog.cap_json_int(catalog.safe_int(raw_v, 0))) > 0
    }
    est_fuel = estimate_escape_fuel_spice(
        docked_mobile, origin_coords=target_planet.coords, dest_coords=dest_coords, researches=state.researches
    )
    pad_floor = compute_planet_escape_fuel_floor(
        state,
        target_planet,
        cfg,
        now_ts=eff_now,
        dest_coords=dest_coords,
        exclude_ships=docked_mobile,
    ).floor_spice
    hold_resv = max(_safe_strategy_int(cfg.fleet_save_fuel_reserve_spice, 500), est_fuel)
    has_s16 = docked_mobile.get("s16", 0) > 0
    min_launch_req = est_fuel if has_s16 else min(hold_resv, 50, est_fuel if est_fuel > 0 else 50)
    escape = plan_escape_flight(
        target_planet,
        target_coords=dest_coords,
        fuel_reserve_spice=hold_resv,
        pad_fuel_floor_spice=pad_floor,
        researches=state.researches,
        min_launch_fuel_spice=min_launch_req,
        resource_weights=weights,
    )
    if not escape.ships or escape.total_capacity <= 0:
        return None
    if not escape.feasible:
        res_spice = max(0, _safe_strategy_int(target_planet.resources.spice, 0))
        need_s = max(escape.needed_fuel_spice, est_fuel, min_launch_req)
        miss_s = max(1, need_s - res_spice)
        from backend.planner.eta import estimate_planet_hourly_economy

        spice_raw = estimate_planet_hourly_economy(state, target_planet).get("spice_per_hr", 0.0)
        spice_hr = max(0.0, float(spice_raw) if isinstance(spice_raw, (int, float)) else 0.0)
        wait_s = (
            round(max(1.0, min(86_400.0 * 30.0, math.ceil(miss_s / (spice_hr / 3600.0)))), 1)
            if spice_hr > 0.0
            else None
        )
        return PlannedAction(
            priority="P0",
            kind="ESCAPE_FLIGHT",
            planet_id=target_planet.planet_id,
            planet_coords=_safe_strategy_str(target_planet.coords),
            target_name=f"Save -> {_safe_strategy_str(escape.target_coords)}",
            cost=Resources(),
            missing=Resources(spice=miss_s),
            wait_seconds=wait_s,
            reason=(
                f"P0 escape awaiting fuel: Not enough Spice — missing {fmt_compact_int(miss_s)} Spice "
                f"(need {fmt_compact_int(need_s)}, have {fmt_compact_int(res_spice)})"
            ),
            executable_now=False,
        )
    rem_s = alert_remaining_seconds(primary_alert, now_ts=eff_now)
    if launch_now:
        rsn = _safe_strategy_str(escape.reason)
        can_exec = bool(cfg.allow_fleetsave)
    else:
        rem_min = max(1, int(round((rem_s or 0.0) / 60.0)))
        prefix = "Hub " if planet_has_docked_starbases(target_planet) else ""
        rsn = (
            f"{prefix}Escape scheduled at arrival minus 20 min "
            f"({rem_min} min to impact; watching): {_safe_strategy_str(escape.reason)}"
        )
        can_exec = False
    return PlannedAction(
        priority="P0",
        kind="ESCAPE_FLIGHT",
        planet_id=target_planet.planet_id,
        planet_coords=_safe_strategy_str(target_planet.coords),
        target_name=f"Save -> {_safe_strategy_str(escape.target_coords)}",
        cost=escape.cargo,
        reason=rsn,
        executable_now=can_exec,
    )


def append_hostile_escape_actions(
    state: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    now_ts: float | None = None,
) -> None:
    """Append P0 `ALERT_HOSTILE` + hub-first `ESCAPE_FLIGHT` actions for incoming hostile attacks."""
    del active
    eff_now = effective_now_ts(state, now_ts=now_ts)
    hub_id = resolve_starbase_hub_planet_id(state)
    attack_alerts = [a for a in (state.fleet_alerts or ()) if is_attack_alert_active(a, now_ts=eff_now)]
    if not attack_alerts:
        return
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=eff_now)
    weights = extract_escape_resource_weights(state)
    for alert in attack_alerts:
        targets = resolve_alert_target_planets(state, alert, hub_planet_id=hub_id)
        alert_planet = targets[0] if targets else state.active_planet()
        if alert_planet is None:
            continue
        actions.append(
            PlannedAction(
                priority="P0",
                kind="ALERT_HOSTILE",
                planet_id=alert_planet.planet_id,
                planet_coords=_safe_strategy_str(alert_planet.coords),
                target_name="Escape flight / Fleet Save",
                reason=f"Hostile fleet detected: {_safe_strategy_str(alert.summary)}",
                executable_now=False,
            )
        )

    plan_targets, _ = plan_ready_escape_targets(state, now_ts=eff_now)
    outbound_escape_origins = {
        normalize_coords(str(getattr(q, "origin_coords", "") or ""))
        for q in (state.active_queues or ())
        if str(getattr(q, "category", "") or "").strip().lower() == "fleet"
        and "escape" in str(getattr(q, "name", "") or "").lower()
        and "↩" not in str(getattr(q, "name", "") or "")
        and "return" not in str(getattr(q, "detail", "") or "").lower()
    }
    for target_planet, primary_alert, launch_now in plan_targets:
        act = _build_planet_hostile_escape_action(
            state,
            cfg,
            target_planet,
            primary_alert,
            launch_now,
            eff_now=eff_now,
            locked_pids=locked_pids,
            weights=weights,
            outbound_escape_origins=outbound_escape_origins,
        )
        if act is not None:
            actions.append(act)


def hold_hostile_locked_fleet_actions(
    state: GameState,
    actions: Sequence[PlannedAction],
    *,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Drop non-escape fleet actions originating from or targeting planets under active/5m-post-impact lock."""
    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    if not locked_pids:
        return list(actions)
    locked_coords = {
        norm for p in (state.planets or ()) if p.planet_id in locked_pids and (norm := normalize_coords(p.coords or ""))
    }
    kept: list[PlannedAction] = []
    for act in actions:
        if act.kind in _HOSTILE_LOCKED_FLEET_KINDS:
            if act.planet_id in locked_pids or normalize_coords(act.planet_coords or "") in locked_coords:
                continue
            if act.kind in ("TRANSPORT", "STATION") and act.target_id in locked_pids:
                continue
            dest_coords = extract_coords_from_text(str(act.target_name or ""))
            if dest_coords and dest_coords in locked_coords:
                continue
        kept.append(act)
    return kept


def init_fleet_escape_and_save(
    state_for_plan: GameState,
    active: PlanetState,
    cfg: StrategyConfig,
    existing_plan: Sequence[PlannedAction],
    now_ts: float | None,
) -> list[PlannedAction]:
    """Build initial P0 escape, standing starbase save, and escape-recall fleet actions."""
    actions: list[PlannedAction] = []
    append_hostile_escape_actions(state_for_plan, active, cfg, actions, now_ts=now_ts)
    actions.extend(
        plan_standing_starbase_save_actions(
            state_for_plan, cfg, existing_plan=[*existing_plan, *actions], now_ts=now_ts
        )
    )
    actions.extend(plan_escape_recall_actions(state_for_plan, cfg, now_ts=now_ts))
    return actions


__all__ = [
    "_build_planet_hostile_escape_action",
    "append_hostile_escape_actions",
    "hold_hostile_locked_fleet_actions",
    "init_fleet_escape_and_save",
]
