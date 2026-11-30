"""Heuristic-layer `open_price` gating adapters shared by raid, spy, and Hub-loan planners."""

from __future__ import annotations

from collections.abc import Mapping

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.simulator import RaidRecommendation
from backend.core._open_price_missions import (
    evaluate_attack_open_price,
    evaluate_spy_open_price,
    gate_transport_action_open_price,
)
from backend.core.model import GameState, PlanetState, PlannedAction, Resources
from backend.core.open_price import OpenPriceVerdict
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._transport_format import format_loan_action


def resolve_attack_open_price_hold(
    state: GameState,
    ctx: _FleetContext,
    origin: PlanetState,
    rec: RaidRecommendation,
    ships: Mapping[str, int],
) -> str | None:
    """Return `open_price` hold reason when expected `ATTACK` plunder fails threshold, else `None`."""
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    cargo_cap = fleet_cargo_capacity(ships, miner_spec_level=miner_spec) if ships else 0
    verdict = evaluate_attack_open_price(
        state,
        planet_id=origin.planet_id,
        plunder_res=rec.combat.expected_loot,
        cargo_cap=cargo_cap if cargo_cap > 0 else None,
        is_tutorial=ctx.tutorial_fight_pending,
        now_ts=ctx.ref_now,
        hostile_locked_pids=ctx.hostile_locked_pids,
    )
    if verdict.allowed or not verdict.hold_reason:
        return None
    return verdict.hold_reason


def resolve_spy_open_price_verdict(
    raw: Mapping[str, object],
    ctx: _FleetContext,
    *,
    plunder_pct: int,
    is_respy: bool,
    spied_res: Resources | None = None,
    res: Resources | None = None,
) -> OpenPriceVerdict:
    """Evaluate a prospective `SPY` probe launch against `open_price`."""
    probe_pid = ctx.pools.probe_planet.planet_id if ctx.pools.probe_planet is not None else 0
    avg_loot = raw.get("avg_attack_loot")
    exp_plunder: Resources | None = None
    if is_respy and res is not None and spied_res is not None:
        pct = max(0.0, float(plunder_pct)) / 100.0
        eff_stock = res if not res.is_zero() else spied_res
        exp_plunder = Resources(
            pig_iron=round(max(0, eff_stock.pig_iron) * pct),
            metal=round(max(0, eff_stock.metal) * pct),
            kryptonite=round(max(0, eff_stock.kryptonite) * pct),
            spice=round(max(0, eff_stock.spice) * pct),
        )
    return evaluate_spy_open_price(
        ctx.state,
        planet_id=probe_pid,
        is_respy=is_respy,
        target_plunder_res=exp_plunder,
        target_avg_loot=avg_loot if isinstance(avg_loot, Mapping) else None,
        is_tutorial=ctx.tutorial_spy_pending,
        now_ts=ctx.ref_now,
        hostile_locked_pids=ctx.hostile_locked_pids,
    )


def format_and_gate_hub_loan(
    state: GameState,
    hub: PlanetState,
    *,
    dest: PlanetState,
    step_label: str,
    wait_hours: float,
    infinite_wait: bool,
    cargo: Resources,
    chosen_ships: Mapping[str, int],
    flight_s: float,
    rem_ships: dict[str, int],
    rem_surp: list[int],
    reserve_starbases: int,
    prefix: str,
    now_ts: float | None = None,
) -> PlannedAction:
    """Build, `open_price`-gate, and deduct pools for an executable `P1 TRANSPORT` hub loan."""
    act = format_loan_action(
        state,
        hub,
        dest=dest,
        step_label=step_label,
        wait_hours=wait_hours,
        infinite_wait=infinite_wait,
        cargo=cargo,
        chosen_ships=chosen_ships,
        flight_s=flight_s,
        reserve_starbases=reserve_starbases,
        prefix=prefix,
    )
    act = gate_transport_action_open_price(state, act, cargo, now_ts=now_ts)
    if not act.executable_now:
        return act
    for sk, qty in chosen_ships.items():
        if (left := max(0, rem_ships.get(sk, 0) - qty)) > 0:
            rem_ships[sk] = left
        else:
            rem_ships.pop(sk, None)
    for idx_r, rk in enumerate(("pig_iron", "metal", "kryptonite", "spice")):
        rem_surp[idx_r] = max(0, rem_surp[idx_r] - getattr(cargo, rk))
    return act


__all__ = [
    "format_and_gate_hub_loan",
    "resolve_attack_open_price_hold",
    "resolve_spy_open_price_verdict",
]
