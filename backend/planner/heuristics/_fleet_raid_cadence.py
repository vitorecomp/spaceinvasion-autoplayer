"""Spacia multi-attack refill cadence guard, net Tx/h ranking, and raid pairing tail helpers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING

from backend.combat.spacia_cadence import (
    SPACIA_CADENCE_HOLD_TAG,
    compute_net_loot_per_tx_hour,
    extract_spacia_refill_map,
    spacia_multi_attack_supported,
)
from backend.combat.specs import plunder_percent_for_specs
from backend.core.model import GameState, PlanetState
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _AttackEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_holds import _AttackCandidate, _AttackWorkPayload, is_threshold_held
from backend.planner.heuristics._fleet_raid_refresh import materialize_raid_candidate
from backend.planner.heuristics._fleet_raid_rules import _RaidRules

if TYPE_CHECKING:
    from backend.planner.heuristics._fleet_raid_fast import _RaidPlanCache
    from backend.planner.heuristics._fleet_slots import _SlotReservations

SPACIA_CADENCE_REASON: str = SPACIA_CADENCE_HOLD_TAG.removeprefix("[Hold: ").removesuffix("]")
_RankTuple = tuple[int, float, float, float, float, int, str]


@dataclass(frozen=True)
class RaidCadenceContext:
    """Shared empire parameters for per-pair net Tx/h scoring and Spacia refill gating."""

    researches: Mapping[str, int]
    rules: _RaidRules
    spacia_refill: Mapping[str, float] | None
    plunder_pct: int
    miner_spec: int
    has_fleet: bool


def build_raid_cadence_context(
    state: GameState,
    ctx: _FleetContext,
    rules: _RaidRules,
    *,
    has_fleet: bool,
) -> RaidCadenceContext:
    """Build invariant empire context for `apply_cand_cadence_and_net` across all candidate pairs."""
    return RaidCadenceContext(
        researches=state.researches,
        rules=rules,
        spacia_refill=extract_spacia_refill_map(ctx.stats_sources),
        plunder_pct=plunder_percent_for_specs(getattr(state, "specs", None)),
        miner_spec=_safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0),
        has_fleet=has_fleet,
    )


def rank_raid_candidate(
    cand: _AttackCandidate,
    target: str,
    *,
    tutorial_fight: bool = False,
    net_per_tx_h: float | None = None,
    full_events_mode: bool = False,
) -> _RankTuple:
    """Rank raid pairs by descending net loot per Transmitter-hour (then priced RPH, loot, speed)."""
    ev_pri = 0 if (full_events_mode and cand.is_spacia) else 1
    if tutorial_fight:
        return (ev_pri, 0.0 if cand.undefended else 1.0, cand.flight_s, -cand.rph, 0.0, cand.planet.planet_id, target)
    primary = cand.priced_rph if net_per_tx_h is None else net_per_tx_h
    return (ev_pri, -primary, -cand.priced_rph, -cand.weighted_res, cand.flight_s, cand.planet.planet_id, target)


def origin_has_raid_slot(
    origin: PlanetState,
    cand: _AttackCandidate | None,
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
) -> bool:
    """Return True if `origin` retains a free slot allowed for this raid candidate."""
    if slots is None:
        return True
    pid = origin.planet_id
    used_now = ctx.used_slots_for(origin) + raids_taken.get(pid, 0)
    max_p = ctx.max_slots_for(origin)
    save_res = ctx.save_res_for(origin)
    full_ev = bool(slots.full_events_mode)
    if used_now >= max_p - save_res:
        return False
    if full_ev and (cand is None or cand.is_spacia):
        return True
    col_res = slots.col_res_by_planet.get(pid, 0)
    if used_now >= max_p - save_res - col_res:
        return False
    if cand is None or cand.large:
        return True
    reserved = save_res + slots.spy_res_for(ctx, origin) + slots.tr_res_by_planet.get(pid, 0) + col_res
    if used_now >= max_p - reserved:
        return False
    rem_low = slots.free_low_slots(ctx, origin, dispatched_low=low_taken.get(pid, 0))
    if rem_low is not None and rem_low <= 0:
        if slots.is_low_value_for(origin, kind="ATTACK", priority="P2", rph=cand.rph, is_priority=False):
            return False
    return True


def _has_docked(pool: Mapping[str, int], ships: Mapping[str, int]) -> bool:
    return all(pool.get(key, 0) >= max(0, count) for key, count in ships.items() if count > 0)


def _cand_safe_to_attack(cand: _AttackCandidate) -> bool:
    return True if cand.rec is None else cand.rec.combat.safe_to_attack


def _pick_unlaunched_raid_pair(
    options: Sequence[_AttackCandidate],
    target: str,
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    docked: Mapping[int, Mapping[str, int]],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
    net_txh: Mapping[tuple[int, str], float],
) -> _AttackCandidate:
    # A fleet that is large enough once its hulls are back is shown before one that is too small.
    full_ev = bool(slots.full_events_mode) if slots is not None else False
    best = min(
        options,
        key=lambda o: (
            not _cand_safe_to_attack(o) or is_threshold_held(o),
            rank_raid_candidate(
                o,
                target,
                tutorial_fight=tut_fight_active,
                net_per_tx_h=net_txh.get((o.planet.planet_id, target)),
                full_events_mode=full_ev,
            ),
        ),
    )
    if not (has_fleet and _cand_safe_to_attack(best) and not is_threshold_held(best)):
        return best
    if _has_docked(docked[best.planet.planet_id], best.ships):
        slot_ok = origin_has_raid_slot(best.planet, best, ctx, slots, raids_taken, low_taken)
        return replace(best, can_exec=False, hold_slots=not slot_ok, large=False) if not slot_ok else best
    return replace(best, can_exec=False, hold_ships=True, large=False)


def finalize_raid_payloads(
    entry_of: Mapping[str, _AttackEntry],
    chosen: Mapping[str, _AttackCandidate],
    with_all_hulls: Mapping[int, Mapping[str, _AttackCandidate]],
    *,
    has_fleet: bool,
    tut_fight_active: bool,
    docked: Mapping[int, Mapping[str, int]],
    ctx: _FleetContext,
    slots: _SlotReservations | None,
    raids_taken: Mapping[int, int],
    low_taken: Mapping[int, int],
    net_txh: Mapping[tuple[int, str], float],
    cache: _RaidPlanCache | None = None,
) -> list[_AttackWorkPayload]:
    """Assemble final `_AttackWorkPayload` list selecting hold explanations for unlaunched targets."""
    payloads: list[_AttackWorkPayload] = []
    for target, entry in entry_of.items():
        picked = chosen.get(target)
        if picked is None:
            options = [scored[target] for scored in with_all_hulls.values() if target in scored]
            if not options:
                continue
            picked = _pick_unlaunched_raid_pair(
                options,
                target,
                has_fleet=has_fleet,
                tut_fight_active=tut_fight_active,
                docked=docked,
                ctx=ctx,
                slots=slots,
                raids_taken=raids_taken,
                low_taken=low_taken,
                net_txh=net_txh,
            )
        final_picked = materialize_raid_candidate(cache, picked, target) if cache is not None else picked
        payloads.append(_AttackWorkPayload(target, entry.tag, entry.target_label, [final_picked]))
    return payloads


def apply_cand_cadence_and_net(
    ctx: _FleetContext,
    cad: RaidCadenceContext,
    entry: _AttackEntry,
    cand: _AttackCandidate,
    *,
    cache: _RaidPlanCache | None = None,
) -> tuple[_AttackCandidate, float]:
    """Strip non-fleet holds, compute net Tx/h, and enforce fail-closed Spacia multi-attack cadence."""
    eff = (
        cand
        if cad.has_fleet
        else replace(
            cand,
            hold_page_cost=0.0,
            hold_fuel_cost=0.0,
            hold_recycle_floor=0.0,
            hold_hub_slot_cost=None,
            hold_open_price="",
        )
    )
    net = compute_net_loot_per_tx_hour(
        eff.weighted_res,
        eff.ships,
        origin_coords=eff.planet.coords,
        target_coords=entry.norm_coords,
        flight_s=eff.flight_s,
        researches=cad.researches,
        page_cost_res=cad.rules.view_price_res,
        miner_spec_level=cad.miner_spec,
    )
    if entry.slot.is_spacia and not ctx.tutorial_fight_pending and not cad.rules.full_events_mode:
        atk_24h = ctx.bash_tracker.attacks_last_24h(entry.norm_coords, timestamp=ctx.ref_now)
        if not spacia_multi_attack_supported(
            is_spacia=True,
            attacks_24h=atk_24h,
            target_coords=entry.norm_coords,
            spacia_refill_rph=cad.spacia_refill,
            ref_plunder_pct=cad.plunder_pct,
            flight_s=eff.flight_s,
            ships=eff.ships,
            origin_coords=eff.planet.coords,
            researches=cad.researches,
            page_cost_res=cad.rules.view_price_res,
            rph_floor=max(cad.rules.min_rph, eff.hold_recycle_floor),
            miner_spec_level=cad.miner_spec,
        ):
            if eff.rec is None and cache is not None:
                eff = materialize_raid_candidate(cache, eff, entry.norm_coords)
            if eff.rec is not None:
                eff = replace(
                    eff,
                    can_exec=False,
                    hold_tut=False,
                    rec=replace(
                        eff.rec,
                        combat=replace(eff.rec.combat, safe_to_attack=False, reason=SPACIA_CADENCE_REASON),
                    ),
                )
            else:
                eff = replace(eff, can_exec=False, hold_tut=False)
    return eff, net
