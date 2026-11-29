"""Pre-dispatch `open_price` guard before opening `internalFleet` (or preflight galaxy scans)."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import replace
import time

from backend.combat.cargo import extract_target_debris_components, fleet_cargo_capacity
from backend.combat.specs import plunder_percent_for_specs
from backend.core._open_price_missions import (
    evaluate_attack_open_price,
    evaluate_recycle_open_price,
    evaluate_spy_open_price,
    evaluate_transport_open_price,
    gate_station_action_open_price,
)
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import GameState, PlannedAction, Resources
from backend.core.open_price import (
    OpenPriceVerdict,
    has_open_price_hold_marker,
    is_open_price_active,
    is_open_price_exempt,
)
from backend.runtime.bridge._context import BridgeContext
from backend.runtime.bridge._exec_preflight_cache import lookup_attack_target_row, lookup_known_debris_total
from backend.runtime.bridge._exec_preflight_hostile import resolve_view_price_state_source
from backend.runtime.bridge._helpers import safe_api_float, safe_api_int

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
        gated = gate_station_action_open_price(eff_state, planned, now_ts=eff_now)
        if gated.executable_now:
            return None
        return OpenPriceVerdict(False, False, True, "day", 0.0, 0.0, 0.0, gated.reason)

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

    row = _lookup_target_row(ctx, eff_state, norm_target)
    if kind == "ATTACK":
        plunder_pct = plunder_percent_for_specs(eff_state.specs)
        stock = _resources_from_row(row.get("resources") if isinstance(row, Mapping) else None)
        if stock.total() <= 0 and planned.cost.total() > 0:
            stock = planned.cost
        if stock.total() <= 0:
            return None
        return evaluate_attack_open_price(
            eff_state,
            planet_id=planned.planet_id,
            plunder_res=_plunder_from_stock(stock, plunder_pct),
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


def check_fleet_open_price_abort_msg(
    ctx: BridgeContext,
    cmd: str,
    state: GameState,
    planned: PlannedAction,
    *,
    now_ts: float | None = None,
) -> str | None:
    """Return an abort string before `internalFleet` when `open_price` rejects `planned`."""
    if planned.kind.upper() not in _PREFLIGHT_GATED_KINDS:
        return None
    eff_now = time.time() if now_ts is None else float(now_ts)
    eff_state = _preflight_state(ctx, state)
    if is_open_price_exempt(planned, state=eff_state, cmd=cmd, now_ts=eff_now):
        return None
    if has_open_price_hold_marker(planned.reason):
        return f"Aborted before internalFleet: {planned.reason}"
    if not is_open_price_active(eff_state):
        return None
    verdict = _evaluate_preflight_verdict(ctx, eff_state, cmd, planned, eff_now)
    if verdict is not None and not verdict.allowed:
        return f"Aborted before internalFleet: {planned.kind} blocked {verdict.hold_reason}."
    return None


__all__ = ["check_fleet_open_price_abort_msg"]
