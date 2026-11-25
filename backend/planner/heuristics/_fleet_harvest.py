"""Multi-planet unified RECYCLE and ATTACK origin assignment ranked by resources per hour."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
import math
import re

from backend.combat.cargo import fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
    format_flight_duration,
)
from backend.combat.harvest_floor import MAX_RECYCLE_OUTBOUND_SECONDS, effective_colony_harvest_floor
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core import catalog
from backend.core.config import StrategyConfig
from backend.core.event_rules import RUBBLE_EVENT_PREFIX
from backend.core.model import GameState, PlanetState, has_in_flight_fleet_from_planet
from backend.core.raid_ships import format_raid_fleet_note
from backend.core.raid_slots import LARGE_RAID_NOTE
from backend.planner.heuristics._common import (
    _safe_strategy_int,
    _safe_strategy_str,
)
from backend.planner.heuristics._fleet_context import _AttackEntry, _DebrisEntry, _FleetContext
from backend.planner.heuristics._fleet_raid_pairs import _AttackCandidate, _AttackWorkPayload, plan_raid_pairs
from backend.planner.heuristics._fleet_slots import _SlotReservations
from backend.planner.heuristics._rubble_event import select_rubblefields_event_choices
from backend.planner.heuristics._types import PlannedAction

_HarvestSortKey = tuple[int, float, int, float]


@dataclass(frozen=True)
class _RecycleCandidate:
    planet: PlanetState
    qty: int
    exp_rubble: int
    flight_s: float
    rph: float
    can_exec: bool
    hold_inflight: bool


@dataclass(frozen=True)
class _DebrisWorkPayload:
    entry: _DebrisEntry
    candidates: list[_RecycleCandidate]
    is_event: bool = False


@dataclass(frozen=True)
class _HarvestWorkItem:
    neg_best_rph: float
    kind: str
    debris: _DebrisWorkPayload | None = None
    attack: _AttackWorkPayload | None = None


def _evaluate_debris_work_items(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    debris_entries: Sequence[_DebrisEntry],
    *,
    yardstick: SlotYardstickSnapshot | None = None,
) -> list[_HarvestWorkItem]:
    debris_count = len(debris_entries)
    miner_spec_rec = _safe_strategy_int((getattr(state, "specs", None) or {}).get("miner", 0), 0)
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec_rec))
    ev_choices, ev_anchor = select_rubblefields_event_choices(
        state, cfg, ctx, debris_entries, yardstick=yardstick, per_rec_cap=per_rec_cap, miner_spec=miner_spec_rec
    )

    items: list[_HarvestWorkItem] = []
    for entry in debris_entries:
        ev_sel = ev_choices.get(entry.norm_coords)
        if ev_sel is not None:
            cands = [
                _RecycleCandidate(c.planet, c.qty, c.exp_rubble, c.flight_s, c.rph, c.can_exec, False)
                for c in ev_sel.candidates
            ]
            sort_rph = max(ev_sel.candidates[0].rph, ev_anchor - ev_sel.nearest_flight_s * 1e-3)
            items.append(_HarvestWorkItem(-sort_rph, "RECYCLE", debris=_DebrisWorkPayload(entry, cands, is_event=True)))
            continue
        rec_cands: list[_RecycleCandidate] = []
        best_rph_d = -1.0
        for rp in ctx.pools.recycler_planets:
            avail_s11_rp = max(1, _safe_strategy_int(rp.ships.get("s11", 0), 1))
            if ctx.tutorial_recycle_pending or debris_count <= 1:
                rec_qty_rp = avail_s11_rp
            elif entry.known_debris > 0:
                rec_qty_rp = max(1, min(avail_s11_rp, math.ceil(entry.known_debris / per_rec_cap)))
            else:
                rec_qty_rp = max(
                    1, min(avail_s11_rp, max(2, math.ceil(DEFAULT_UNKNOWN_DEBRIS_RESOURCES / per_rec_cap)))
                )
            rec_cap_rp = fleet_cargo_capacity({"s11": rec_qty_rp}, miner_spec_level=miner_spec_rec)
            exp_rubble_rp = (
                min(entry.known_debris, rec_cap_rp)
                if entry.known_debris > 0
                else min(rec_cap_rp, DEFAULT_UNKNOWN_DEBRIS_RESOURCES)
            )
            rec_flight_rp = estimate_fleet_flight_seconds(
                rp.coords, entry.norm_coords, {"s11": rec_qty_rp}, researches=state.researches, round_trip=True
            )
            if (rec_flight_rp / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
                continue
            if not ctx.tutorial_recycle_pending and rec_flight_rp > 12.0 * 3600.0:
                rp_g_m = re.match(r"(\d{1,2}):", _safe_strategy_str(rp.coords).strip())
                tg_m = re.match(r"(\d{1,2}):", entry.norm_coords)
                if rp_g_m and tg_m and int(rp_g_m.group(1)) != int(tg_m.group(1)):
                    continue
            rec_rph_rp = estimate_resource_per_hour(exp_rubble_rp, rec_flight_rp)
            eff_floor = effective_colony_harvest_floor(cfg, yardstick, rp.planet_id)
            if not ctx.tutorial_recycle_pending and eff_floor > 0.0 and rec_rph_rp < eff_floor - 1e-6:
                continue
            hold_rec_rp = bool(ctx.tutorial_recycle_pending and has_in_flight_fleet_from_planet(state, rp))
            can_exec_rp = bool((cfg.allow_raids or cfg.allow_galaxy_scan) and not hold_rec_rp)
            rec_cands.append(
                _RecycleCandidate(rp, rec_qty_rp, exp_rubble_rp, rec_flight_rp, rec_rph_rp, can_exec_rp, hold_rec_rp)
            )
            if rec_rph_rp > best_rph_d:
                best_rph_d = rec_rph_rp
        if rec_cands:
            items.append(_HarvestWorkItem(-best_rph_d, "RECYCLE", debris=_DebrisWorkPayload(entry, rec_cands)))
    return items


def _has_low_headroom(
    slots: _SlotReservations,
    soft_low_slots: Mapping[int, int],
    planet: PlanetState,
    *,
    kind: str,
    priority: str,
    rph: float,
    is_priority: bool = False,
    reason: str = "",
) -> bool:
    if not slots.is_low_value_for(
        planet, kind=kind, priority=priority, rph=rph, is_priority=is_priority, reason=reason
    ):
        return True
    if planet.planet_id not in soft_low_slots:
        return True
    return bool(soft_low_slots[planet.planet_id] > 0)


def _assign_recycle_item(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: dict[int, int],
    soft_low_slots: dict[int, int],
    soft_s11: dict[int, int],
    payload: _DebrisWorkPayload,
) -> tuple[_HarvestSortKey, PlannedAction]:
    entry = payload.entry
    ev_rsn = RUBBLE_EVENT_PREFIX if payload.is_event else ""
    best_rc = min(
        payload.candidates,
        key=lambda c: (
            0
            if (
                c.can_exec
                and slots.free_harvest_slots(ctx, c.planet) > 0
                and _has_low_headroom(
                    slots, soft_low_slots, c.planet, kind="RECYCLE", priority="P2", rph=c.rph, reason=ev_rsn
                )
            )
            else 1,
            0
            if (
                soft_free_slots.get(c.planet.planet_id, 0) > 0
                and _has_low_headroom(
                    slots, soft_low_slots, c.planet, kind="RECYCLE", priority="P2", rph=c.rph, reason=ev_rsn
                )
            )
            else 1,
            0 if soft_s11.get(c.planet.planet_id, 0) >= c.qty else 1,
            c.flight_s if payload.is_event else -c.rph,
            -c.rph,
            -c.exp_rubble,
            c.planet.planet_id,
        ),
    )
    rp = best_rc.planet
    if (
        best_rc.can_exec
        and slots.free_harvest_slots(ctx, rp) > 0
        and _has_low_headroom(slots, soft_low_slots, rp, kind="RECYCLE", priority="P2", rph=best_rc.rph, reason=ev_rsn)
    ):
        if soft_free_slots.get(rp.planet_id, 0) > 0:
            soft_free_slots[rp.planet_id] -= 1
        if (
            rp.planet_id in soft_low_slots
            and slots.is_low_value_for(rp, kind="RECYCLE", priority="P2", rph=best_rc.rph, reason=ev_rsn)
            and soft_low_slots[rp.planet_id] > 0
        ):
            soft_low_slots[rp.planet_id] -= 1
        soft_s11[rp.planet_id] = max(0, soft_s11.get(rp.planet_id, 0) - best_rc.qty)

    rec_dur_txt = format_flight_duration(best_rc.flight_s)
    rec_rph_txt = catalog.fmt_compact_int(round(best_rc.rph), grouped=True)
    rec_res_txt = catalog.fmt_compact_int(best_rc.exp_rubble, grouped=True)
    rec_lbl = f"Rubble -> {entry.norm_coords}" + (
        f" ({entry.owner or entry.pname})" if (entry.owner or entry.pname) else ""
    )
    rec_prefix = (
        "Tutorial recycle: "
        if ctx.tutorial_recycle_pending
        else (f"{RUBBLE_EVENT_PREFIX} " if payload.is_event else "")
    )
    est_tag = "est. " if entry.known_debris <= 0 else ""
    clear_tag = "1x clear · " if payload.is_event else ""
    rec_reason = (
        f"{rec_prefix}Harvest ~{rec_res_txt} {est_tag}rubble at {entry.norm_coords} with {best_rc.qty} Recycler(s) "
        f"({clear_tag}{rec_dur_txt} RT · {rec_rph_txt} res/h)"
    )
    if best_rc.hold_inflight:
        rec_reason += " [Hold: Own fleet in transit]"
    elif not (cfg.allow_raids or cfg.allow_galaxy_scan):
        rec_reason += " [Hold: allow_raids/allow_galaxy_scan disabled in Config]"
    return (
        (
            0 if best_rc.can_exec else 1,
            best_rc.flight_s if payload.is_event else -best_rc.rph,
            -best_rc.exp_rubble,
            best_rc.flight_s,
        ),
        PlannedAction(
            priority="P2",
            kind="RECYCLE",
            planet_id=rp.planet_id,
            planet_coords=_safe_strategy_str(rp.coords),
            target_id=11,
            target_level=best_rc.qty,
            target_name=rec_lbl,
            reason=rec_reason,
            executable_now=best_rc.can_exec,
        ),
    )


def _build_attack_gate_note(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    best_ac: _AttackCandidate,
    hold_for_escape_tutorial: bool,
) -> str:
    gates: list[str] = []
    if best_ac.hold_tut:
        gates.append("tutorial raid fleet already in transit")
    if hold_for_escape_tutorial:
        gates.append("tutorial escape flight pending")
    if not ctx.pools.has_attack_fleet:
        gates.append("need stationed attack/transport ships")
    if not cfg.allow_raids:
        gates.append("allow_raids=false in Config")
    rec = best_ac.rec
    if not rec.combat.safe_to_attack:
        gates.append(rec.combat.reason)
    if best_ac.hold_ships:
        gates.append("its hulls fly a better raid this cycle")
    floor = _safe_strategy_int(best_ac.hold_cargo_floor, 0)
    if floor > 0:
        room_txt = catalog.fmt_compact_int(fleet_cargo_capacity(best_ac.ships), grouped=True)
        floor_txt = catalog.fmt_compact_int(floor, grouped=True)
        gates.append(f"fleet too small for a target attacked in the last day ({room_txt} of {floor_txt} cargo room)")
    return f" [Hold: {'; '.join(gates)}]" if gates else " [Safe >=1.4x]"


def _assign_attack_item(
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    soft_free_slots: dict[int, int],
    soft_low_slots: dict[int, int],
    payload: _AttackWorkPayload,
) -> tuple[_HarvestSortKey, PlannedAction]:
    best_ac = min(
        payload.candidates,
        key=lambda c: (
            0
            if (
                c.can_exec
                and slots.free_harvest_slots(ctx, c.planet) > 0
                and _has_low_headroom(
                    slots, soft_low_slots, c.planet, kind="ATTACK", priority="P2", rph=c.rph, is_priority=c.large
                )
            )
            else 1,
            0
            if (
                soft_free_slots.get(c.planet.planet_id, 0) > 0
                and _has_low_headroom(
                    slots, soft_low_slots, c.planet, kind="ATTACK", priority="P2", rph=c.rph, is_priority=c.large
                )
            )
            else 1,
            -c.rph,
            -c.total_res,
            c.flight_s,
            c.planet.planet_id,
        ),
    )
    ap = best_ac.planet
    rec = best_ac.rec
    if (
        best_ac.can_exec
        and slots.free_harvest_slots(ctx, ap) > 0
        and _has_low_headroom(
            slots, soft_low_slots, ap, kind="ATTACK", priority="P2", rph=best_ac.rph, is_priority=best_ac.large
        )
    ):
        if soft_free_slots.get(ap.planet_id, 0) > 0:
            soft_free_slots[ap.planet_id] -= 1
        if (
            ap.planet_id in soft_low_slots
            and slots.is_low_value_for(ap, kind="ATTACK", priority="P2", rph=best_ac.rph, is_priority=best_ac.large)
            and soft_low_slots[ap.planet_id] > 0
        ):
            soft_low_slots[ap.planet_id] -= 1
    hold_for_escape_tutorial = bool(ctx.tutorial_escape_pending and not ctx.tutorial_fight_pending)
    atk_dur_txt = format_flight_duration(best_ac.flight_s)
    atk_rph_txt = catalog.fmt_compact_int(round(best_ac.rph), grouped=True)
    atk_res_txt = catalog.fmt_compact_int(best_ac.total_res, grouped=True)
    if best_ac.total_res > 0:
        loot_note = f"~{atk_res_txt} res ({atk_dur_txt} RT · {atk_rph_txt} res/h)"
    elif rec.loot_spice_equivalent > 0:
        loot_disp = (
            catalog.fmt_compact_int(round(rec.loot_spice_equivalent), grouped=True)
            if math.isfinite(rec.loot_spice_equivalent)
            else "INF"
        )
        loot_note = f"~{loot_disp} SpEq plunder ({atk_dur_txt} RT)"
    else:
        loot_note = f"scouted inactive target ({atk_dur_txt} RT)"
    gate_suffix = _build_attack_gate_note(cfg, ctx, best_ac, hold_for_escape_tutorial)
    fleet_note = f" {format_raid_fleet_note(best_ac.ships)}" if ctx.pools.has_attack_fleet else ""
    if best_ac.large and best_ac.can_exec:
        fleet_note += f" {LARGE_RAID_NOTE}"
    tut_prefix = "Tutorial fight: " if ctx.tutorial_fight_pending else ""
    atk_prio = "P1" if (ctx.tutorial_fight_pending and rec.combat.safe_to_attack) else "P2"
    ratio_disp: float | str = rec.combat.power_ratio if rec.combat.power_ratio != float("inf") else "INF"
    sort_key: _HarvestSortKey = (
        (
            0 if best_ac.can_exec else 1,
            0.0 if best_ac.undefended else 1.0,
            int(round(best_ac.flight_s)),
            -best_ac.rph,
        )
        if ctx.tutorial_fight_pending
        else (0 if best_ac.can_exec else 1, -best_ac.rph, -best_ac.total_res, best_ac.flight_s)
    )
    return (
        sort_key,
        PlannedAction(
            priority=atk_prio,
            kind="ATTACK",
            planet_id=ap.planet_id,
            planet_coords=_safe_strategy_str(ap.coords),
            target_name=payload.target_label,
            reason=f"{tut_prefix}{payload.tag} raid {loot_note} (ratio {ratio_disp}x){gate_suffix}{fleet_note}",
            executable_now=best_ac.can_exec,
        ),
    )


def _plan_unified_harvest(
    state: GameState,
    cfg: StrategyConfig,
    ctx: _FleetContext,
    slots: _SlotReservations,
    debris_entries: Sequence[_DebrisEntry],
    attack_entries: Sequence[_AttackEntry],
    *,
    raid_payloads: Sequence[_AttackWorkPayload] | None = None,
) -> tuple[list[tuple[_HarvestSortKey, PlannedAction]], list[tuple[_HarvestSortKey, PlannedAction]]]:
    """Evaluate and greedily assign multi-planet RECYCLE and ATTACK actions by top res/h."""
    soft_free_slots: dict[int, int] = {p.planet_id: slots.free_harvest_slots(ctx, p) for p in state.planets}
    soft_low_slots: dict[int, int] = {
        p.planet_id: rem_low for p in state.planets if (rem_low := slots.free_low_slots(ctx, p)) is not None
    }
    soft_s11: dict[int, int] = {
        p.planet_id: max(0, _safe_strategy_int(p.ships.get("s11", 0), 0)) for p in ctx.pools.recycler_planets
    }
    work_items = _evaluate_debris_work_items(state, cfg, ctx, debris_entries, yardstick=slots.yardstick)
    resolved_raids = (
        list(raid_payloads) if raid_payloads is not None else plan_raid_pairs(state, cfg, ctx, attack_entries)
    )
    work_items.extend(
        _HarvestWorkItem(-payload.candidates[0].rph, "ATTACK", attack=payload) for payload in resolved_raids
    )
    work_items.sort(key=lambda item: (item.neg_best_rph, item.kind))

    recycle_actions: list[tuple[_HarvestSortKey, PlannedAction]] = []
    scored_attacks: list[tuple[_HarvestSortKey, PlannedAction]] = []
    for item in work_items:
        if item.kind == "RECYCLE" and item.debris is not None:
            recycle_actions.append(
                _assign_recycle_item(cfg, ctx, slots, soft_free_slots, soft_low_slots, soft_s11, item.debris)
            )
        elif item.attack is not None:
            scored_attacks.append(_assign_attack_item(cfg, ctx, slots, soft_free_slots, soft_low_slots, item.attack))
    return recycle_actions, scored_attacks
