"""Pre-dispatch `open_price` guard before opening `internalFleet` (or preflight galaxy scans)."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import replace
import re
import time

from backend.combat.cargo import extract_target_debris_components, fleet_cargo_capacity
from backend.combat.specs import plunder_percent_for_specs
from backend.core._open_price_missions import (
    evaluate_attack_open_price,
    evaluate_recycle_open_price,
    evaluate_spy_open_price,
    evaluate_station_action_open_price,
    evaluate_transport_open_price,
)
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.open_price import (
    OpenPriceVerdict,
    has_open_price_hold_marker,
    is_open_price_active,
    is_open_price_exempt,
    open_price_night_pricing_scope,
)
from backend.core.raid_ships import parse_raid_fleet_note
from backend.planner.provenance import find_planned_action
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_preflight_cache import lookup_attack_target_row, lookup_known_debris_total
from backend.runtime.bridge._exec_preflight_hostile import resolve_view_price_state_source
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int
from backend.runtime.bridge._helpers_sig import is_commander_automation_request

_PREFLIGHT_GATED_KINDS: frozenset[str] = frozenset({"ATTACK", "RECYCLE", "SPY", "TRANSPORT", "STATION"})


def _preflight_state(ctx: BridgeContext, state: GameState) -> GameState:
    src = resolve_view_price_state_source(ctx, state)
    if isinstance(src, Mapping):
        return replace(state, raid_stats=dict(src))
    return state


def _lookup_target_row(ctx: BridgeContext, state: GameState, norm_target: str) -> Mapping[str, object] | None:
    for row in (*tuple(state.raid_targets or ()), *tuple(ctx.raid_targets or ())):
        if isinstance(row, Mapping):
            rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
            if rc == norm_target:
                return row
    found = lookup_attack_target_row(ctx, norm_target)
    return found if found else None


def _resources_from_row(res_obj: object) -> Resources:
    if isinstance(res_obj, Resources):
        return res_obj
    if isinstance(res_obj, Mapping):
        return Resources(
            pig_iron=max(0, safe_api_int(res_obj.get("pig_iron"), 0)),
            metal=max(0, safe_api_int(res_obj.get("metal"), 0)),
            kryptonite=max(0, safe_api_int(res_obj.get("kryptonite"), 0)),
            spice=max(0, safe_api_int(res_obj.get("spice"), 0)),
        )
    return Resources()


def _plunder_from_stock(stock: Resources, pct: int) -> Resources:
    frac = max(0.0, float(pct)) / 100.0
    return Resources(
        pig_iron=round(max(0, stock.pig_iron) * frac),
        metal=round(max(0, stock.metal) * frac),
        kryptonite=round(max(0, stock.kryptonite) * frac),
        spice=round(max(0, stock.spice) * frac),
    )


def _lookup_debris_tuple(ctx: BridgeContext, state: GameState, norm_target: str) -> tuple[int, int, int, int] | None:
    amt = ctx.galaxy_debris_amounts.get(norm_target)
    if isinstance(amt, Mapping):
        tup = (
            max(0, safe_api_int(amt.get("pig_iron"), 0)),
            max(0, safe_api_int(amt.get("metal"), 0)),
            max(0, safe_api_int(amt.get("kryptonite"), 0)),
            max(0, safe_api_int(amt.get("spice"), 0)),
        )
        if sum(tup) > 0:
            return tup
    for row in (*tuple(state.raid_targets or ()), *tuple(ctx.raid_targets or ())):
        if isinstance(row, Mapping):
            rc = normalize_coords(str(row.get("coords") or row.get("target_coords") or ""))
            if rc == norm_target:
                comp = extract_target_debris_components(row)
                if comp is not None:
                    return comp
    return None


def _evaluate_target_preflight(
    ctx: BridgeContext,
    eff_state: GameState,
    cmd: str,
    planned: PlannedAction,
    norm_target: str,
    eff_now: float,
) -> OpenPriceVerdict | None:
    kind = planned.kind.upper()
    row = _lookup_target_row(ctx, eff_state, norm_target)
    if kind == "ATTACK":
        plunder_pct = plunder_percent_for_specs(eff_state.specs)
        stock = _resources_from_row(row.get("resources") if isinstance(row, Mapping) else None)
        if stock.total() <= 0:
            return None
        ships = parse_raid_fleet_note(planned.reason)
        miner_spec = safe_api_int(eff_state.specs.get("miner", 0), 0)
        cargo_cap = fleet_cargo_capacity(ships, miner_spec_level=miner_spec) if ships else None
        return evaluate_attack_open_price(
            eff_state,
            planet_id=planned.planet_id,
            plunder_res=_plunder_from_stock(stock, plunder_pct),
            cargo_cap=cargo_cap if (cargo_cap is not None and cargo_cap > 0) else None,
            cmd=cmd,
            priority=planned.priority,
            reason=planned.reason,
            now_ts=eff_now,
        )
    if kind == "SPY":
        t_low = f"{planned.target_name or ''} {planned.reason or ''}".lower()
        if "free slot" in t_low:
            return None
        has_intel = bool(
            isinstance(row, Mapping)
            and (bool(row.get("has_spy_intel")) or safe_api_float(row.get("last_spied_ts"), 0.0) > 0.0)
        )
        plunder_pct = plunder_percent_for_specs(eff_state.specs)
        stock = _resources_from_row(row.get("resources") if isinstance(row, Mapping) else None)
        plunder = _plunder_from_stock(stock, plunder_pct) if stock.total() > 0 else None
        avg_l = row.get("avg_attack_loot") if isinstance(row, Mapping) else None
        return evaluate_spy_open_price(
            eff_state,
            planet_id=planned.planet_id,
            is_respy=has_intel,
            target_plunder_res=plunder,
            target_avg_loot=avg_l if isinstance(avg_l, Mapping) else None,
            cmd=cmd,
            reason=planned.reason,
            now_ts=eff_now,
        )
    return None


def _is_synthetic_api_reason(reason: object) -> bool:
    raw = str(reason or "").strip()
    return not raw or raw.startswith("API ")


def _has_explicit_planner_metadata(planned: PlannedAction) -> bool:
    return planned.manual_queue_id is not None or not _is_synthetic_api_reason(planned.reason)


def _resource_l1_delta(a: Resources, b: Resources) -> int:
    return (
        abs(int(a.pig_iron) - int(b.pig_iron))
        + abs(int(a.metal) - int(b.metal))
        + abs(int(a.kryptonite) - int(b.kryptonite))
        + abs(int(a.spice) - int(b.spice))
    )


def _evaluate_preflight_verdict(
    ctx: BridgeContext,
    eff_state: GameState,
    cmd: str,
    planned: PlannedAction,
    eff_now: float,
) -> OpenPriceVerdict | None:
    kind = planned.kind.upper()
    if kind == "TRANSPORT":
        if planned.cost.total() <= 0:
            return None
        low_r = str(planned.reason or "").lower()
        relieves = any(tag in low_r for tag in ("overflow", "relieves", "capped"))
        return evaluate_transport_open_price(
            eff_state,
            planet_id=planned.planet_id,
            cargo=planned.cost,
            relieves_capped_storage=relieves,
            cmd=cmd,
            priority=planned.priority,
            reason=planned.reason,
            now_ts=eff_now,
        )
    if kind == "STATION":
        if planned.manual_queue_id is None and _is_synthetic_api_reason(planned.reason):
            return None
        rem_end_h = resolve_remaining_end_hours(eff_state, ctx.strategy_config, now_ts=eff_now)
        horizon_h = min(4.0, rem_end_h) if rem_end_h is not None else 4.0
        has_combat = "combat support" in str(planned.reason or "").lower()
        verdict = evaluate_station_action_open_price(
            eff_state,
            planned,
            has_combat_need=has_combat,
            horizon_hours=horizon_h,
            cmd=cmd,
            now_ts=eff_now,
        )
        return None if verdict.allowed else verdict

    norm_target = extract_coords_from_text(f"{planned.target_name or ''} {planned.reason or ''}")
    if not norm_target:
        return None
    if kind == "RECYCLE":
        parts = norm_target.split(":")
        t_gal = safe_api_int(parts[0], 0) if len(parts) == 3 else 0
        t_sys = safe_api_int(parts[1], 0) if len(parts) == 3 else 0
        known_deb = lookup_known_debris_total(ctx, eff_state, norm_target, t_gal, t_sys)
        deb_tuple = _lookup_debris_tuple(ctx, eff_state, norm_target)
        miner_spec = safe_api_int(eff_state.specs.get("miner", 0), 0)
        per_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
        n_s11 = max(1, safe_api_int(planned.target_level, 1))
        exp_rubble = min(known_deb, n_s11 * per_cap) if known_deb > 0 else 0
        return evaluate_recycle_open_price(
            eff_state,
            planet_id=planned.planet_id,
            known_debris=known_deb,
            exp_rubble=exp_rubble,
            debris_resources=deb_tuple,
            cmd=cmd,
            reason=planned.reason,
            now_ts=eff_now,
        )
    return _evaluate_target_preflight(ctx, eff_state, cmd, planned, norm_target, eff_now)


_STATION_HULL_RE = re.compile(r"\b(\d{1,9})x (s\d{1,3})\b", re.ASCII)


def _action_ship_sig(action: PlannedAction) -> tuple[tuple[str, int], ...]:
    for field in (action.target_name, action.reason):
        counts: dict[str, int] = {}
        for qty_s, hull in _STATION_HULL_RE.findall(str(field or "")):
            counts[hull] = counts.get(hull, 0) + int(qty_s)
        if counts:
            return tuple(sorted(counts.items()))
    return ()


def _same_route_candidate(cand: PlannedAction, planned: PlannedAction) -> bool:
    if cand.kind != planned.kind or int(cand.planet_id) != int(planned.planet_id):
        return False
    if cand.target_id is not None and planned.target_id is not None:
        return cand.target_id == planned.target_id
    return extract_coords_from_text(cand.target_name) == extract_coords_from_text(planned.target_name)


def _match_plan_candidate(plan: Sequence[PlannedAction], planned: PlannedAction) -> PlannedAction | None:
    kind = str(planned.kind or "").upper()
    if kind == "TRANSPORT" and planned.cost.total() > 0:
        same_route = [cand for cand in plan if _same_route_candidate(cand, planned) and cand.cost.total() > 0]
        exact = [cand for cand in same_route if cand.cost == planned.cost]
        if exact:
            return next((cand for cand in exact if cand.executable_now), exact[0])
        near: list[tuple[int, int, PlannedAction]] = []
        for cand in same_route:
            delta = _resource_l1_delta(cand.cost, planned.cost)
            max_tot = max(cand.cost.total(), planned.cost.total())
            if delta <= max(1_000, max_tot // 10):
                near.append((delta, 0 if cand.executable_now else 1, cand))
        if near:
            near.sort(key=lambda item: (item[0], item[1]))
            return near[0][2]
        return None
    if kind == "STATION":
        exec_ships = _action_ship_sig(planned)
        cands = []
        for cand in plan:
            if not _same_route_candidate(cand, planned):
                continue
            cand_ships = _action_ship_sig(cand)
            if exec_ships and cand_ships:
                if exec_ships == cand_ships:
                    cands.append(cand)
            elif cand.target_level is None or planned.target_level is None or cand.target_level == planned.target_level:
                cands.append(cand)
        return next((cand for cand in cands if cand.executable_now), cands[0]) if cands else None
    match = find_planned_action(plan, planned)
    if (
        match is not None
        and kind == "RECYCLE"
        and match.target_level is not None
        and planned.target_level is not None
        and match.target_level != planned.target_level
    ):
        return None
    return match


_FLEET_NOTE_SUFFIX_RE = re.compile(r"\[Fleet: [^\]]*\]", re.ASCII)


def _resolve_commander_planned_action(ctx: BridgeContext, planned: PlannedAction) -> PlannedAction:
    """Recover planner metadata (exemptions, fleet note, priority, queue id) lost over HTTP."""
    match: PlannedAction | None = None
    for _plan_ts, plan in reversed(ctx.plan_eval.plan_history):
        match = _match_plan_candidate(plan, planned)
        if match is not None:
            break
    if match is None:
        return planned
    raw_reason = str(planned.reason or "").strip()
    eff_reason = match.reason or planned.reason
    if raw_reason and not _is_synthetic_api_reason(raw_reason):
        eff_reason = planned.reason
    elif (
        str(planned.kind or "").upper() == "ATTACK"
        and (m_fl := _FLEET_NOTE_SUFFIX_RE.search(raw_reason)) is not None
        and _FLEET_NOTE_SUFFIX_RE.search(eff_reason) is None
    ):
        eff_reason = f"{eff_reason} {m_fl.group(0)}".strip()
    return replace(
        planned,
        priority=match.priority,
        reason=eff_reason,
        target_name=match.target_name or planned.target_name,
        target_level=planned.target_level if planned.target_level is not None else match.target_level,
        manual_queue_id=match.manual_queue_id if planned.manual_queue_id is None else planned.manual_queue_id,
        cost=planned.cost if planned.cost.total() > 0 else match.cost,
    )


def check_fleet_open_price_abort_msg(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    now_ts: float | None = None,
) -> str | None:
    """Return an abort string before `internalFleet` when `open_price` rejects `planned`."""
    if bool(ctx.strategy_config.full_boost_enabled):
        return None
    if planned.kind.upper() not in _PREFLIGHT_GATED_KINDS:
        return None
    is_auto = is_commander_automation_request()
    eff_cmd = "execute_next" if is_auto else cmd
    eff_planned = (
        _resolve_commander_planned_action(ctx, planned)
        if (is_auto and not _has_explicit_planner_metadata(planned))
        else planned
    )
    eff_now = time.time() if now_ts is None else float(now_ts)
    eff_state = _preflight_state(ctx, state)
    with open_price_night_pricing_scope(
        bool(ctx.strategy_config.open_price_night_pricing),
        full_boost=bool(ctx.strategy_config.full_boost_enabled),
    ):
        if is_open_price_exempt(eff_planned, state=eff_state, cmd=eff_cmd, now_ts=eff_now):
            return None
        if has_open_price_hold_marker(eff_planned.reason):
            return f"Aborted before internalFleet: {eff_planned.reason}"
        if not is_open_price_active(eff_state):
            return None
        verdict = _evaluate_preflight_verdict(ctx, eff_state, eff_cmd, eff_planned, eff_now)
        if verdict is not None and not verdict.allowed:
            return f"Aborted before internalFleet: {eff_planned.kind} blocked {verdict.hold_reason}."
    return None


__all__ = ["check_fleet_open_price_abort_msg"]
