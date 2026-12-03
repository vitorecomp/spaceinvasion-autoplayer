"""Execution-time fleet-slot yardstick telemetry (`details_json`) and runtime slot-cap helpers."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    flight_slot_value_per_hour,
)
from backend.combat.slot_yardstick import (
    SLOT_RESERVE_HOLD_NEEDLE,
    SlotYardstickSnapshot,
    format_slot_yardstick_hold_tag,
    is_low_value_flight,
    parse_reason_rph,
    parse_reason_rt_seconds,
    summarize_slot_yardstick,
)
from backend.combat.specs import plunder_percent_for_specs
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.event_rules import is_rubble_event_action
from backend.core.full_events import is_full_events_priority_action
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.raid_slots import is_priority_raid_slot_action
from backend.parsing import parse_station_ships_spec
from backend.planner.provenance import find_planned_action
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._helpers import safe_api_int
from backend.session.executor import ExecutionResult

FLEET_TELEMETRY_KINDS: frozenset[str] = frozenset({"ATTACK", "RECYCLE", "TRANSPORT", "STATION"})


def _res_sum(res: Resources | None) -> int:
    if res is None:
        return 0
    return max(0, int(res.pig_iron)) + max(0, int(res.metal)) + max(0, int(res.kryptonite)) + max(0, int(res.spice))


def _resolve_origin(state: GameState, action: PlannedAction) -> tuple[int, str, PlanetState | None]:
    pid = safe_api_int(action.planet_id, 0)
    coords = normalize_coords(str(action.planet_coords or ""))
    planet = next((p for p in state.planets if pid > 0 and p.planet_id == pid), None)
    if planet is None and coords:
        planet = next((p for p in state.planets if normalize_coords(p.coords) == coords), None)
    if planet is None:
        planet = state.active_planet() or (state.planets[0] if state.planets else None)
    eff_pid = planet.planet_id if planet is not None and pid <= 0 else pid
    eff_coords = coords or (normalize_coords(planet.coords) if planet is not None else "")
    return eff_pid, eff_coords, planet


def _extract_ships(res: ExecutionResult, match: PlannedAction | None, kind: str) -> dict[str, int]:
    for text in (
        res.message,
        res.action.target_name,
        res.action.reason,
        match.reason if match is not None else "",
    ):
        parsed = parse_station_ships_spec(str(text or ""))
        if parsed:
            return parsed
    if kind == "RECYCLE":
        return {"s11": max(1, safe_api_int(res.action.target_level, 1))}
    return {"s1": 1}


def _lookup_target_row(ctx: BridgeContext, state: GameState, dest_coords: str) -> Mapping[str, object] | None:
    if not dest_coords:
        return None
    for src in (state.raid_targets, ctx.raid_targets):
        for row in src or ():
            if isinstance(row, Mapping):
                rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
                if rc == dest_coords:
                    return row
    if ctx.db is not None:
        db_row = ctx.db.get_spy_target_by_coords(dest_coords)
        if isinstance(db_row, Mapping):
            return db_row
    return None


def _estimate_attack_value(
    ctx: BridgeContext,
    state: GameState,
    dest_coords: str,
    ships: Mapping[str, int],
    match: PlannedAction | None,
    flight_s: float,
) -> int:
    specs = state.specs or {}
    miner_lvl = safe_api_int(specs.get("miner", 0), 0)
    plunder_pct = plunder_percent_for_specs(specs)
    trow = _lookup_target_row(ctx, state, dest_coords)
    if trow is not None:
        raw_res = trow.get("resources")
        res_src: Mapping[str, object] = raw_res if isinstance(raw_res, Mapping) else trow
        plunder = sum(
            (max(0, safe_api_int(res_src.get(rk, 0), 0)) * plunder_pct) // 100
            for rk in ("pig_iron", "metal", "kryptonite", "spice")
        )
        if plunder > 0:
            cap = fleet_cargo_capacity(ships, miner_spec_level=miner_lvl)
            return min(plunder, cap) if cap > 0 else plunder
    if match is not None:
        mr = parse_reason_rph(match.reason)
        mrt = parse_reason_rt_seconds(match.reason) or flight_s
        if mr is not None and mr > 0.0 and mrt > 0.0:
            return int(round(mr * (mrt / 3600.0)))
    return 0


def _estimate_recycle_value(
    ctx: BridgeContext,
    state: GameState,
    dest_coords: str,
    ships: Mapping[str, int],
    match: PlannedAction | None,
    flight_s: float,
) -> int:
    miner_lvl = safe_api_int((state.specs or {}).get("miner", 0), 0)
    cap = fleet_cargo_capacity(ships, miner_spec_level=miner_lvl)
    deb_map = ctx.galaxy_debris_amounts.get(dest_coords)
    deb_tot = 0
    if isinstance(deb_map, Mapping):
        deb_tot = sum(
            max(0, safe_api_int(deb_map.get(rk, 0), 0)) for rk in ("pig_iron", "metal", "kryptonite", "spice")
        )
    if deb_tot <= 0:
        trow = _lookup_target_row(ctx, state, dest_coords)
        if trow is not None:
            raw_deb = trow.get("debris")
            if isinstance(raw_deb, Mapping):
                deb_tot = sum(
                    max(0, safe_api_int(raw_deb.get(rk, 0), 0)) for rk in ("pig_iron", "metal", "kryptonite", "spice")
                )
            else:
                deb_tot = sum(
                    max(0, safe_api_int(trow.get(k, 0), 0))
                    for k in ("debris_pig_iron", "debris_metal", "debris_kryptonite", "debris_spice")
                )
    if deb_tot > 0:
        return min(deb_tot, cap) if cap > 0 else deb_tot
    if match is not None:
        mr = parse_reason_rph(match.reason)
        mrt = parse_reason_rt_seconds(match.reason) or flight_s
        if mr is not None and mr > 0.0 and mrt > 0.0:
            return int(round(mr * (mrt / 3600.0)))
    return min(DEFAULT_UNKNOWN_DEBRIS_RESOURCES, cap) if cap > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES


def build_fleet_launch_telemetry(
    ctx: BridgeContext,
    state: GameState,
    res: ExecutionResult,
    *,
    slot_limits: Mapping[int, int] | None = None,
) -> dict[str, object] | None:
    """Compute exact launch yardstick metadata persisted into `action_history.details_json`."""
    kind = str(res.action.kind or "").upper()
    if not res.executed or res.dry_run or kind not in FLEET_TELEMETRY_KINDS:
        return None
    match: PlannedAction | None = None
    for _pts, plan in reversed(ctx.plan_eval.plan_history):
        match = find_planned_action(plan, res.action)
        if match is not None:
            break

    origin_pid, orig_coords, _planet = _resolve_origin(state, res.action)
    dest_coords = extract_coords_from_text(str(res.action.target_name or "")) or extract_coords_from_text(
        str(res.message or "")
    )
    ships = _extract_ships(res, match, kind)
    if orig_coords and dest_coords:
        flight_s = estimate_fleet_flight_seconds(
            orig_coords, dest_coords, ships, researches=state.researches, round_trip=(kind != "STATION")
        )
    else:
        flight_s = parse_reason_rt_seconds(match.reason if match is not None else res.action.reason) or 3600.0

    if kind == "TRANSPORT":
        value_total = _res_sum(res.action.cost) or (_res_sum(match.cost) if match is not None else 0)
    elif kind == "ATTACK":
        value_total = _estimate_attack_value(ctx, state, dest_coords, ships, match, flight_s)
    elif kind == "RECYCLE":
        value_total = _estimate_recycle_value(ctx, state, dest_coords, ships, match, flight_s)
    else:
        value_total = 0

    rph = flight_slot_value_per_hour(value_total, flight_s)
    yardstick = summarize_slot_yardstick(state, ctx.strategy_config, fleet_slot_limits=slot_limits)
    col_m = yardstick.colony_for(origin_pid)
    r_hi = col_m.R_hi if col_m is not None else None
    eff_prio = str((match.priority if match is not None else res.action.priority) or "P2")
    eff_is_prio = is_priority_raid_slot_action(match or res.action)
    is_full_ev_launch = bool(ctx.strategy_config.full_events_mode) and (
        is_full_events_priority_action(match or res.action, state=state, config=ctx.strategy_config)
        or is_full_events_priority_action(res.action, state=state, config=ctx.strategy_config)
    )

    if is_full_ev_launch:
        slot_cls = "event"
    elif kind in ("STATION", "TRANSPORT") or eff_prio in ("P0", "P1") or eff_is_prio:
        slot_cls = "high"
    elif kind == "RECYCLE":
        if bool(ctx.strategy_config.rubble_event_bypass_low_cap) and (
            is_rubble_event_action(match) or is_rubble_event_action(res.action)
        ):
            slot_cls = "event"
        else:
            slot_cls = "high" if (r_hi is not None and rph >= r_hi - 1e-6) else "low"
    else:
        slot_cls = "low" if is_low_value_flight(kind=kind, priority=eff_prio, rph=rph, r_hi=r_hi) else "high"

    return {
        "origin_planet_id": int(origin_pid),
        "flight_seconds_round_trip": round(float(flight_s), 2),
        "value_total": int(value_total),
        "value_per_slot_hour": float(rph),
        "slot_class": slot_cls,
    }


def estimate_action_slot_rph(state: GameState, act: PlannedAction) -> float:
    """Return `res/h` for `act` from its reason tag, else cost/ships estimate."""
    parsed = parse_reason_rph(act.reason)
    if parsed is not None:
        return parsed
    if act.kind == "TRANSPORT":
        val = _res_sum(act.cost)
        if val <= 0:
            return 0.0
        dest = extract_coords_from_text(str(act.target_name or ""))
        orig = normalize_coords(str(act.planet_coords or ""))
        ships = parse_station_ships_spec(str(act.reason or "")) or {"s1": 1}
        if orig and dest:
            fs = estimate_fleet_flight_seconds(orig, dest, ships, researches=state.researches, round_trip=True)
            return flight_slot_value_per_hour(val, fs)
    return 0.0


def apply_yardstick_low_cap_hold(
    state: GameState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    fleet_slot_limits: Mapping[int, int],
    reserved_spy_by_pid: Mapping[int, int],
) -> tuple[list[PlannedAction], bool]:
    """Enforce per-colony `low_cap` holds in `apply_fleet_slot_holds` parity with the planner."""
    if not bool(cfg.slot_yardstick_enabled):
        return actions, False
    yardstick: SlotYardstickSnapshot = summarize_slot_yardstick(
        state,
        cfg,
        fleet_slot_limits=fleet_slot_limits,
        reserved_spy_by_pid=reserved_spy_by_pid,
    )
    dispatched_low: dict[int, int] = {}
    out: list[PlannedAction] = []
    changed = False
    for act in actions:
        if not act.executable_now or act.kind not in ("RECYCLE", "ATTACK"):
            out.append(act)
            continue
        col_m = yardstick.colony_for(act.planet_id)
        if col_m is None or not col_m.cap_active:
            out.append(act)
            continue
        rph = estimate_action_slot_rph(state, act)
        is_low = is_low_value_flight(
            kind=act.kind,
            priority=act.priority,
            rph=rph,
            r_hi=col_m.R_hi,
            is_priority=is_priority_raid_slot_action(act)
            or (bool(cfg.rubble_event_bypass_low_cap) and is_rubble_event_action(act))
            or (bool(cfg.full_events_mode) and is_full_events_priority_action(act, state=state, config=cfg)),
        )
        if not is_low:
            out.append(act)
            continue
        used_low = col_m.in_flight_low + dispatched_low.get(act.planet_id, 0)
        if used_low >= col_m.low_cap:
            cur_r = str(act.reason or "")
            new_r = (
                cur_r
                if SLOT_RESERVE_HOLD_NEEDLE in cur_r.lower()
                else f"{cur_r} {format_slot_yardstick_hold_tag(col_m.low_cap, col_m.max_slots)}".strip()
            )
            changed = True
            out.append(replace(act, executable_now=False, reason=new_r))
            continue
        dispatched_low[act.planet_id] = dispatched_low.get(act.planet_id, 0) + 1
        out.append(act)
    return out, changed


__all__ = [
    "FLEET_TELEMETRY_KINDS",
    "apply_yardstick_low_cap_hold",
    "build_fleet_launch_telemetry",
    "estimate_action_slot_rph",
]
