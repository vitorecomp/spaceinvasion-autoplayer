"""Final ordered fleet mission assembly and harvest cap helper."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.spacia_cadence import compute_net_loot_per_tx_hour
from backend.core.config import StrategyConfig
from backend.core.full_events import is_full_events_priority_action
from backend.core.model import GameState
from backend.core.raid_slots import keep_slots_for_large_raids
from backend.planner.heuristics._common import _safe_strategy_int
from backend.planner.heuristics._fleet_context import _FleetContext
from backend.planner.heuristics._fleet_harvest import _HarvestSortKey
from backend.planner.heuristics._fleet_helper_builds import _ColonizeSortKey, _ColonySpySortKey
from backend.planner.heuristics._fleet_raid_holds import _AttackWorkPayload
from backend.planner.heuristics._fleet_raid_rules import _raid_rules
from backend.planner.heuristics._fleet_scan_plan import _next_spiral_scan_action
from backend.planner.heuristics._fleet_targets import _SpySortKey
from backend.planner.heuristics._types import PlannedAction

_KEPT_RAIDS_BEYOND_CAP: int = 3
_KEPT_LOW_YIELD_RAIDS_BEYOND_CAP: int = 2


def _balance_recycle_origins(
    head_items: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    base_idxs: list[int],
) -> list[int]:
    """Swap excess RECYCLEs (> per_origin_cap) only for under-represented origin RECYCLEs of matching readiness."""
    origins_with_work = {act.planet_id for _, act in head_items if act.kind == "RECYCLE"}
    rec_in_base = [i for i in base_idxs if head_items[i][1].kind == "RECYCLE"]
    if len(origins_with_work) <= 1 or len(rec_in_base) <= 3:
        return base_idxs
    per_origin_cap = max(3, math.ceil(len(rec_in_base) / len(origins_with_work)))
    counts: dict[int, int] = {}
    for i in rec_in_base:
        pid = head_items[i][1].planet_id
        counts[pid] = counts.get(pid, 0) + 1
    donors = [i for i in reversed(rec_in_base) if counts.get(head_items[i][1].planet_id, 0) > per_origin_cap]
    if not donors:
        return base_idxs
    base_set = set(base_idxs)
    out_set = set(base_idxs)
    for rep_idx, (_sk, rep_act) in enumerate(head_items):
        if rep_idx in base_set or rep_act.kind != "RECYCLE":
            continue
        rep_pid = rep_act.planet_id
        if counts.get(rep_pid, 0) >= per_origin_cap:
            continue
        donor_idx = next(
            (
                d
                for d in donors
                if d in out_set
                and counts.get(head_items[d][1].planet_id, 0) > per_origin_cap
                and head_items[d][1].executable_now == rep_act.executable_now
            ),
            None,
        )
        if donor_idx is None:
            continue
        d_pid = head_items[donor_idx][1].planet_id
        out_set.remove(donor_idx)
        out_set.add(rep_idx)
        counts[d_pid] -= 1
        counts[rep_pid] = counts.get(rep_pid, 0) + 1
    return sorted(out_set)


def _keep_harvest_actions(
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
    harvest_cap: int,
    *,
    attack_net_txh: Mapping[str, float] | None = None,
    full_events_mode: bool = False,
    state: GameState | None = None,
    cfg: StrategyConfig | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Keep up to `harvest_cap` primary harvest/Spacia actions, plus Stage-0 idle raids on remaining slots."""
    head_items = [item for item in harvest_actions if item[0][0] < 10]
    stage0_items = sorted((item for item in harvest_actions if item[0][0] >= 10), key=lambda item: item[0])
    if full_events_mode:
        ev_idxs = [
            i
            for i, (_sk, act) in enumerate(head_items)
            if act.executable_now and is_full_events_priority_action(act, state=state, config=cfg, now_ts=now_ts)
        ]
        ev_set = set(ev_idxs)
        rem_cap = max(0, harvest_cap - len(ev_idxs))
        non_ev_idxs = [i for i in range(len(head_items)) if i not in ev_set]
        bal_non_ev = _balance_recycle_origins(head_items, non_ev_idxs[:rem_cap]) if rem_cap > 0 else []
        kept_idxs = [*ev_idxs, *bal_non_ev]
    else:
        kept_idxs = _balance_recycle_origins(head_items, list(range(min(harvest_cap, len(head_items)))))
    kept_set = set(kept_idxs)
    kept = [head_items[idx][1] for idx in kept_idxs]
    cut_raids = sorted(
        (
            head_items[idx]
            for idx in range(len(head_items))
            if idx not in kept_set and head_items[idx][1].kind == "ATTACK"
        ),
        key=lambda item: item[0][1:],
    )
    kept.extend(act for _, act in cut_raids[:_KEPT_RAIDS_BEYOND_CAP])
    kept_ids = {id(act) for act in kept}
    low_yield_cut = [
        act
        for _, act in cut_raids
        if id(act) not in kept_ids
        and ("page cost" in str(act.reason or "") or "recycle median" in str(act.reason or ""))
    ]
    kept.extend(low_yield_cut[:_KEPT_LOW_YIELD_RAIDS_BEYOND_CAP])
    if attack_net_txh:
        atk_idxs = [i for i, act in enumerate(kept) if act.kind == "ATTACK" and act.target_name in attack_net_txh]
        if len(atk_idxs) > 1:
            ordered_atks = sorted(
                (kept[i] for i in atk_idxs),
                key=lambda act: (
                    0 if act.executable_now else 1,
                    0
                    if (
                        full_events_mode
                        and act.executable_now
                        and is_full_events_priority_action(act, state=state, config=cfg, now_ts=now_ts)
                    )
                    else 1,
                    -attack_net_txh[act.target_name],
                    act.target_name,
                ),
            )
            for idx, act in zip(atk_idxs, ordered_atks, strict=True):
                kept[idx] = act
    if not stage0_items:
        return kept
    stage0_exec = [act for _, act in stage0_items if act.executable_now]
    stage0_holds = [act for _, act in stage0_items if not act.executable_now]
    primary_exec = [act for act in kept if act.executable_now]
    primary_holds = [act for act in kept if not act.executable_now]
    return [*primary_exec, *stage0_exec, *primary_holds, *stage0_holds]


def _has_usable_tutorial_fight_attack(harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]]) -> bool:
    for _, act in harvest_actions:
        if act.kind != "ATTACK":
            continue
        if act.executable_now:
            return True
        rsn_l = str(act.reason or "").lower()
        if "[safe" in rsn_l or "in transit" in rsn_l or "allow_raids=false" in rsn_l or "need stationed" in rsn_l:
            return True
    return False


def _maybe_tutorial_bootstrap_scan(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    spy_actions: Sequence[tuple[_SpySortKey, PlannedAction]],
    harvest_actions: Sequence[tuple[_HarvestSortKey, PlannedAction]],
) -> PlannedAction | None:
    if ctx.tutorial_fight_pending and not _has_usable_tutorial_fight_attack(harvest_actions):
        return _next_spiral_scan_action(state, cfg, ctx)
    if ctx.tutorial_spy_pending and not spy_actions and not harvest_actions:
        return _next_spiral_scan_action(state, cfg, ctx)
    return None


def _order_primary_fleet_actions(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    full_ev: bool,
    event_flight_actions: Sequence[PlannedAction],
    kept_harvest: list[PlannedAction],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    transport_actions: list[PlannedAction],
    colonize_actions: list[tuple[tuple[int, int, int, int, int], PlannedAction]],
    station_actions: list[PlannedAction],
    colony_ship_build_act: PlannedAction | None,
    designated_probe_build_act: PlannedAction | None,
) -> list[PlannedAction]:
    out_actions: list[PlannedAction] = []
    if full_ev:
        ev_harvest = [
            a
            for a in kept_harvest
            if a.executable_now and is_full_events_priority_action(a, state=state, config=cfg, now_ts=ctx.ref_now)
        ]
        ev_h_ids = {id(a) for a in ev_harvest}
        other_harvest = [a for a in kept_harvest if id(a) not in ev_h_ids]
        spy_actions.sort(key=lambda item: item[0])
        ev_spies = [
            a
            for _, a in spy_actions
            if a.executable_now and is_full_events_priority_action(a, state=state, config=cfg, now_ts=ctx.ref_now)
        ]
        ev_s_ids = {id(a) for a in ev_spies}
        other_spies = [a for _, a in spy_actions if id(a) not in ev_s_ids][:2]
        out_actions.extend(event_flight_actions)
        out_actions.extend(ev_harvest)
        out_actions.extend(ev_spies)
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colony_spy_actions[:2])
        out_actions.extend(other_spies)
    else:
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in colony_spy_actions[:2])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_actions.extend(act for _, act in spy_actions[:2])
        other_harvest = kept_harvest
    out_actions.extend(transport_actions)
    if colonize_actions:
        colonize_actions.sort(key=lambda item: item[0])
        out_actions.extend(act for _, act in colonize_actions)
    out_actions.extend(station_actions)
    if colony_ship_build_act is not None:
        out_actions.append(colony_ship_build_act)
    if designated_probe_build_act is not None:
        out_actions.append(designated_probe_build_act)
    if not full_ev:
        out_actions.extend(event_flight_actions)
    out_actions.extend(other_harvest)
    return out_actions


def _assemble_fleet_output(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    transport_actions: list[PlannedAction],
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]],
    station_actions: list[PlannedAction],
    colony_ship_build_act: PlannedAction | None,
    designated_probe_build_act: PlannedAction | None,
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]],
    event_flight_actions: Sequence[PlannedAction] = (),
    attack_net_txh: Mapping[str, float] | None = None,
) -> list[PlannedAction]:
    """Assemble final ordered fleet mission actions according to tutorial, tier, and scan fallbacks."""
    if ctx.tutorial_spy_pending and spy_actions:
        spy_actions.sort(key=lambda item: item[0])
        out_tut_spy = [act for _, act in spy_actions[:3]]
        if designated_probe_build_act is not None:
            out_tut_spy.insert(0, designated_probe_build_act)
        if colony_ship_build_act is not None:
            out_tut_spy.insert(0, colony_ship_build_act)
        return out_tut_spy

    tut_boot_scan = _maybe_tutorial_bootstrap_scan(state, cfg, ctx, spy_actions, harvest_actions)

    full_ev = bool(getattr(cfg, "full_events_mode", False))
    if (
        event_flight_actions
        or transport_actions
        or station_actions
        or colonize_actions
        or colony_spy_actions
        or colony_ship_build_act is not None
        or harvest_actions
    ):
        kept_harvest: list[PlannedAction] = []
        if harvest_actions:
            harvest_actions.sort(key=lambda item: item[0])
            harvest_cap = min(12, max(5, 3 * max(len(ctx.pools.attack_planets), len(ctx.pools.recycler_planets), 1)))
            kept_harvest = _keep_harvest_actions(
                harvest_actions,
                harvest_cap,
                attack_net_txh=attack_net_txh,
                full_events_mode=full_ev,
                state=state,
                cfg=cfg,
                now_ts=ctx.ref_now,
            )
        out_actions = _order_primary_fleet_actions(
            state,
            cfg,
            ctx,
            full_ev=full_ev,
            event_flight_actions=event_flight_actions,
            kept_harvest=kept_harvest,
            spy_actions=spy_actions,
            colony_spy_actions=colony_spy_actions,
            transport_actions=transport_actions,
            colonize_actions=colonize_actions,
            station_actions=station_actions,
            colony_ship_build_act=colony_ship_build_act,
            designated_probe_build_act=designated_probe_build_act,
        )
        if tut_boot_scan is not None:
            out_actions.append(tut_boot_scan)
        return out_actions

    if spy_actions or colony_spy_actions or designated_probe_build_act is not None:
        out_spy_only = [a for a in (colony_ship_build_act, designated_probe_build_act) if a is not None]
        if colony_spy_actions:
            colony_spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in colony_spy_actions[:3])
        if spy_actions:
            spy_actions.sort(key=lambda item: item[0])
            out_spy_only.extend(act for _, act in spy_actions[:3])
        if tut_boot_scan is not None:
            out_spy_only.append(tut_boot_scan)
        return out_spy_only
    return [a for a in (colony_ship_build_act, tut_boot_scan) if a is not None]


def attack_net_txh_by_target(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    payloads: Sequence[_AttackWorkPayload],
) -> dict[str, float]:
    """Return `{target_label: net_loot_per_tx_h}` for ordering planned ATTACK actions."""
    if ctx.tutorial_fight_pending:
        return {}
    miner_spec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    rules = _raid_rules(cfg, state, ctx)
    out: dict[str, float] = {}
    for payload in payloads:
        if not payload.candidates:
            continue
        best = max(
            compute_net_loot_per_tx_hour(
                c.weighted_res,
                c.ships,
                origin_coords=c.planet.coords,
                target_coords=payload.norm_coords,
                flight_s=c.flight_s,
                researches=state.researches,
                page_cost_res=rules.view_price_res,
                miner_spec_level=miner_spec,
            )
            for c in payload.candidates
        )
        out[payload.target_label] = best
    return out


def finalize_combat_plan(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    *,
    colony_spy_actions: list[tuple[_ColonySpySortKey, PlannedAction]],
    spy_actions: list[tuple[_SpySortKey, PlannedAction]],
    transport_actions: list[PlannedAction],
    colonize_actions: list[tuple[_ColonizeSortKey, PlannedAction]],
    station_actions: list[PlannedAction],
    colony_ship_build_act: PlannedAction | None,
    designated_probe_build_act: PlannedAction | None,
    harvest_actions: list[tuple[_HarvestSortKey, PlannedAction]],
    raid_payloads: Sequence[_AttackWorkPayload],
    event_flight_actions: Sequence[PlannedAction] = (),
) -> list[PlannedAction]:
    """Assemble final fleet output ordered by net Tx/h and reserve slots for large raids."""
    planned = _assemble_fleet_output(
        state,
        cfg,
        ctx,
        colony_spy_actions=colony_spy_actions,
        spy_actions=spy_actions,
        transport_actions=transport_actions,
        colonize_actions=colonize_actions,
        station_actions=station_actions,
        colony_ship_build_act=colony_ship_build_act,
        designated_probe_build_act=designated_probe_build_act,
        harvest_actions=harvest_actions,
        event_flight_actions=event_flight_actions,
        attack_net_txh=attack_net_txh_by_target(state, cfg, ctx, raid_payloads),
    )
    return keep_slots_for_large_raids(
        planned,
        {p.planet_id: ctx.used_slots_for(p) for p in state.planets},
        {p.planet_id: max(0, ctx.max_slots_for(p) - ctx.save_res_for(p)) for p in state.planets},
        state=state,
        full_events_mode=bool(getattr(cfg, "full_events_mode", False)),
        config=cfg,
        now_ts=ctx.ref_now,
    )
