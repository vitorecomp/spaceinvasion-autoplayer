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
    estimate_planned_action_value_inputs,
    evaluate_slot_value_gate,
    extract_scaled_resource_bundle,
    format_slot_value_gate_hold_tag,
    format_slot_yardstick_hold_tag,
    is_low_value_flight,
    parse_reason_rph,
    parse_reason_rt_seconds,
    summarize_slot_yardstick,
    weighted_rph_from_bundle,
)
from backend.combat.specs import plunder_percent_for_specs
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.event_rules import is_rubble_event_action
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.raid_slots import is_priority_raid_slot_action
from backend.parsing import parse_station_ships_spec
from backend.planner.heuristics._fleet_slot_value import resolve_slot_resource_weights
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


def _estimate_attack_payload(
    ctx: BridgeContext,
    state: GameState,
    dest_coords: str,
    ships: Mapping[str, int],
    match: PlannedAction | None,
    flight_s: float,
) -> tuple[int, dict[str, int]]:
    specs = state.specs or {}
    miner_lvl = safe_api_int(specs.get("miner", 0), 0)
    plunder_pct = plunder_percent_for_specs(specs)
    trow = _lookup_target_row(ctx, state, dest_coords)
    if trow is not None:
        raw_res = trow.get("resources")
        res_src: Mapping[str, object] = raw_res if isinstance(raw_res, Mapping) else trow
        raw_plunder = {
            rk: (max(0, safe_api_int(res_src.get(rk, 0), 0)) * plunder_pct) // 100
            for rk in ("pig_iron", "metal", "kryptonite", "spice")
        }
        plunder = sum(raw_plunder.values())
        if plunder > 0:
            cap = fleet_cargo_capacity(ships, miner_spec_level=miner_lvl)
            tot = min(plunder, cap) if cap > 0 else plunder
            return tot, extract_scaled_resource_bundle(raw_plunder, cap_total=tot)
    if match is not None:
        mr = parse_reason_rph(match.reason)
        mrt = parse_reason_rt_seconds(match.reason) or flight_s
        if mr is not None and mr > 0.0 and mrt > 0.0:
            return int(round(mr * (mrt / 3600.0))), {}
    return 0, {}


def _estimate_recycle_payload(
    ctx: BridgeContext,
    state: GameState,
    dest_coords: str,
    ships: Mapping[str, int],
    match: PlannedAction | None,
    flight_s: float,
) -> tuple[int, dict[str, int]]:
    miner_lvl = safe_api_int((state.specs or {}).get("miner", 0), 0)
    cap = fleet_cargo_capacity(ships, miner_spec_level=miner_lvl)
    deb_map = ctx.galaxy_debris_amounts.get(dest_coords)
    deb_raw: dict[str, int] = {}
    if isinstance(deb_map, Mapping):
        deb_raw = {
            rk: max(0, safe_api_int(deb_map.get(rk, 0), 0)) for rk in ("pig_iron", "metal", "kryptonite", "spice")
        }
    if sum(deb_raw.values()) <= 0:
        trow = _lookup_target_row(ctx, state, dest_coords)
        if trow is not None:
            raw_deb = trow.get("debris")
            if isinstance(raw_deb, Mapping):
                deb_raw = {
                    rk: max(0, safe_api_int(raw_deb.get(rk, 0), 0))
                    for rk in ("pig_iron", "metal", "kryptonite", "spice")
                }
            else:
                deb_raw = {
                    rk: max(0, safe_api_int(trow.get(f"debris_{rk}", 0), 0))
                    for rk in ("pig_iron", "metal", "kryptonite", "spice")
                }
    deb_tot = sum(deb_raw.values())
    if deb_tot > 0:
        tot = min(deb_tot, cap) if cap > 0 else deb_tot
        return tot, extract_scaled_resource_bundle(deb_raw, cap_total=tot)
    if match is not None:
        mr = parse_reason_rph(match.reason)
        mrt = parse_reason_rt_seconds(match.reason) or flight_s
        if mr is not None and mr > 0.0 and mrt > 0.0:
            return int(round(mr * (mrt / 3600.0))), {}
    return (min(DEFAULT_UNKNOWN_DEBRIS_RESOURCES, cap) if cap > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES), {}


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

    res_bundle: dict[str, int] = {}
    if kind == "TRANSPORT":
        cost_obj = res.action.cost if _res_sum(res.action.cost) > 0 else (match.cost if match is not None else None)
        value_total = _res_sum(cost_obj)
        res_bundle = extract_scaled_resource_bundle(cost_obj) if cost_obj is not None else {}
    elif kind == "ATTACK":
        value_total, res_bundle = _estimate_attack_payload(ctx, state, dest_coords, ships, match, flight_s)
    elif kind == "RECYCLE":
        value_total, res_bundle = _estimate_recycle_payload(ctx, state, dest_coords, ships, match, flight_s)
    else:
        value_total = 0

    rph = flight_slot_value_per_hour(value_total, flight_s)
    sb_weights = resolve_slot_resource_weights(state, ctx.strategy_config)
    yardstick = summarize_slot_yardstick(
        state, ctx.strategy_config, fleet_slot_limits=slot_limits, resource_weights=sb_weights
    )
    col_m = yardstick.colony_for(origin_pid)
    r_hi = col_m.R_hi if col_m is not None else None
    eff_prio = str((match.priority if match is not None else res.action.priority) or "P2")
    eff_is_prio = is_priority_raid_slot_action(match or res.action)
    is_event_recycle = bool(
        kind == "RECYCLE"
        and bool(ctx.strategy_config.rubble_event_bypass_low_cap)
        and (is_rubble_event_action(match) or is_rubble_event_action(res.action))
    )

    if kind in ("STATION", "TRANSPORT") or eff_prio in ("P0", "P1") or eff_is_prio:
        slot_cls = "high"
    elif kind == "RECYCLE":
        slot_cls = "event" if is_event_recycle else ("high" if (r_hi is not None and rph >= r_hi - 1e-6) else "low")
    else:
        slot_cls = "low" if is_low_value_flight(kind=kind, priority=eff_prio, rph=rph, r_hi=r_hi) else "high"

    r_weights = yardstick.value_gate_table.resource_weights if yardstick.value_gate_table is not None else None
    r_low_meq = weighted_rph_from_bundle(res_bundle or None, value_total, flight_s, r_weights)
    vg_dec = evaluate_slot_value_gate(
        yardstick,
        planet_id=origin_pid,
        r_low_meq=r_low_meq,
        flight_rt_s=flight_s,
        check_low_value=(
            kind == "RECYCLE" and not is_event_recycle and eff_prio not in ("P0", "P1") and not eff_is_prio
        ),
    )
    eff_r_hi_meq = vg_dec.r_hi_meq if vg_dec.r_hi_meq is not None else r_hi

    out: dict[str, object] = {
        "origin_planet_id": int(origin_pid),
        "flight_seconds_round_trip": round(float(flight_s), 2),
        "value_total": int(value_total),
        "value_per_slot_hour": float(rph),
        "slot_class": slot_cls,
        "r_low_meq": round(float(vg_dec.r_low_meq), 2),
        "P_need": round(float(vg_dec.p_need), 6) if vg_dec.p_need is not None else None,
        "R_hi_meq": round(float(eff_r_hi_meq), 2) if eff_r_hi_meq is not None else None,
    }
    if sum(res_bundle.values()) > 0:
        out["resources"] = res_bundle
    return out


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


def _hold_with_tag(act: PlannedAction, tag: str) -> PlannedAction:
    cur_r = str(act.reason or "")
    new_r = cur_r if SLOT_RESERVE_HOLD_NEEDLE in cur_r.lower() else f"{cur_r} {tag}".strip()
    return replace(act, executable_now=False, reason=new_r)


def _eval_runtime_yardstick_action(
    state: GameState,
    cfg: StrategyConfig,
    yardstick: SlotYardstickSnapshot,
    act: PlannedAction,
    *,
    r_weights: Mapping[str, float] | None,
    dispatched_low: dict[int, int],
    dispatched_high: dict[int, int],
    dispatched_low_ev: dict[int, int],
) -> tuple[PlannedAction, bool]:
    col_m = yardstick.colony_for(act.planet_id)
    if col_m is None:
        return act, False
    is_ev = bool(cfg.rubble_event_bypass_low_cap) and is_rubble_event_action(act)
    is_exempt = str(act.priority or "").upper() in ("P0", "P1") or is_priority_raid_slot_action(act) or is_ev
    if act.kind == "RECYCLE" and not is_exempt and yardstick.value_gate_table is not None:
        r_low_meq, rt_s = estimate_planned_action_value_inputs(state, act, r_weights)
        if r_low_meq <= 0.0 and parse_reason_rph(act.reason) is None:
            r_low_meq = weighted_rph_from_bundle(None, round(estimate_action_slot_rph(state, act)), 3600.0, r_weights)
        dec = evaluate_slot_value_gate(
            yardstick,
            planet_id=act.planet_id,
            r_low_meq=r_low_meq,
            flight_rt_s=rt_s,
            dispatched_high=dispatched_high.get(act.planet_id, 0),
            dispatched_low_or_event=dispatched_low_ev.get(act.planet_id, 0),
            check_low_value=True,
        )
        if dec.active:
            if not dec.permitted:
                tag = format_slot_value_gate_hold_tag(
                    dec.r_low_meq, float(dec.p_need or 0.0), float(dec.r_hi_meq or 0.0)
                )
                return _hold_with_tag(act, tag), True
            dispatched_low_ev[act.planet_id] = dispatched_low_ev.get(act.planet_id, 0) + 1
            return act, False
    is_low = bool(
        col_m.cap_active
        and is_low_value_flight(
            kind=act.kind,
            priority=act.priority,
            rph=estimate_action_slot_rph(state, act),
            r_hi=col_m.R_hi,
            is_priority=is_exempt,
        )
    )
    if not is_low:
        target_map = dispatched_low_ev if act.kind == "RECYCLE" else dispatched_high
        target_map[act.planet_id] = target_map.get(act.planet_id, 0) + 1
        return act, False
    if col_m.in_flight_low + dispatched_low.get(act.planet_id, 0) >= col_m.low_cap:
        return _hold_with_tag(act, format_slot_yardstick_hold_tag(col_m.low_cap, col_m.max_slots)), True
    dispatched_low[act.planet_id] = dispatched_low.get(act.planet_id, 0) + 1
    dispatched_low_ev[act.planet_id] = dispatched_low_ev.get(act.planet_id, 0) + 1
    return act, False


def apply_yardstick_low_cap_hold(
    state: GameState,
    cfg: StrategyConfig,
    actions: list[PlannedAction],
    *,
    fleet_slot_limits: Mapping[int, int],
    reserved_spy_by_pid: Mapping[int, int],
) -> tuple[list[PlannedAction], bool]:
    """Enforce per-colony 72h value gate or legacy `sigma` `low_cap` holds in bridge parity."""
    if not bool(cfg.slot_yardstick_enabled):
        return actions, False
    yardstick: SlotYardstickSnapshot = summarize_slot_yardstick(
        state,
        cfg,
        fleet_slot_limits=fleet_slot_limits,
        reserved_spy_by_pid=reserved_spy_by_pid,
        resource_weights=resolve_slot_resource_weights(state, cfg),
    )
    dispatched_low: dict[int, int] = {}
    dispatched_high: dict[int, int] = {}
    dispatched_low_ev: dict[int, int] = {}
    r_weights = yardstick.value_gate_table.resource_weights if yardstick.value_gate_table is not None else None
    out: list[PlannedAction] = []
    changed = False
    for act in actions:
        if not act.executable_now:
            out.append(act)
            continue
        if act.kind in ("TRANSPORT", "COLONIZE", "STATION"):
            dispatched_high[act.planet_id] = dispatched_high.get(act.planet_id, 0) + 1
            out.append(act)
            continue
        if act.kind not in ("RECYCLE", "ATTACK"):
            out.append(act)
            continue
        upd_act, did = _eval_runtime_yardstick_action(
            state,
            cfg,
            yardstick,
            act,
            r_weights=r_weights,
            dispatched_low=dispatched_low,
            dispatched_high=dispatched_high,
            dispatched_low_ev=dispatched_low_ev,
        )
        changed = changed or did
        out.append(upd_act)
    return out, changed


__all__ = [
    "FLEET_TELEMETRY_KINDS",
    "apply_yardstick_low_cap_hold",
    "build_fleet_launch_telemetry",
    "estimate_action_slot_rph",
]
