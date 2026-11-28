"""Pure plan_eval telemetry summarizer for the debris harvest funnel."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
import math

from backend.combat.cargo import extract_target_debris_resources, fleet_cargo_capacity
from backend.combat.flight import (
    DEFAULT_UNKNOWN_DEBRIS_RESOURCES,
    estimate_fleet_flight_seconds,
    estimate_resource_per_hour,
)
from backend.combat.harvest_floor import (
    MAX_RECYCLE_OUTBOUND_SECONDS,
    RecycleCostGate,
    effective_colony_harvest_floor,
    extract_recycle_cost_gate,
)
from backend.combat.slot_yardstick import SlotYardstickSnapshot, summarize_slot_yardstick
from backend.core.coercion import coerce_int
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, normalize_coords
from backend.core.model import (
    GameState,
    PlanetState,
    PlannedAction,
    count_in_flight_fleets_for_planet,
    extract_in_flight_recycle_s11_by_coords,
    normalize_planet_type,
)
from backend.planner.heuristics._fleet_slot_limits import fleet_slot_limits
from backend.planner.heuristics._types import _COMBAT_AND_RAID_SHIP_KEYS


def _planet_attack_power(p: PlanetState) -> int:
    ships = getattr(p, "ships", {}) or {}
    return sum(max(0, coerce_int(ships.get(k, 0), 0)) for k in _COMBAT_AND_RAID_SHIP_KEYS)


def _is_debris_reachable_for_planet(
    state: GameState, planet: PlanetState, norm_target: str, qty: int
) -> tuple[bool, float]:
    flight_s = estimate_fleet_flight_seconds(
        str(getattr(planet, "coords", "") or ""),
        norm_target,
        {"s11": max(1, qty)},
        researches=state.researches,
        round_trip=True,
    )
    if (flight_s / 2.0) > MAX_RECYCLE_OUTBOUND_SECONDS + 1e-6:
        return False, flight_s
    if flight_s > 12.0 * 3600.0:
        og = str(getattr(planet, "coords", "") or "").strip().split(":", 1)[0].lstrip("0")
        tg = norm_target.split(":", 1)[0].lstrip("0")
        if og != tg:
            return False, flight_s
    return True, flight_s


def _classify_unplanned_debris_target(
    state: GameState,
    cfg: StrategyConfig,
    rec_planets: Sequence[PlanetState],
    nc: str,
    rem_known: int,
    *,
    rem_s11: Mapping[int, int],
    rem_slots: Mapping[int, int],
    per_rec_cap: int,
    miner_spec: int,
    cost_gate: RecycleCostGate,
    yardstick: SlotYardstickSnapshot,
    can_exec_cfg: bool,
    row_cap_active: bool,
) -> str | None:
    if not rec_planets:
        return "hulls"
    reachable: list[tuple[PlanetState, float]] = []
    for rp in rec_planets:
        ok_dist, fs = _is_debris_reachable_for_planet(
            state, rp, nc, max(1, coerce_int(rem_s11.get(rp.planet_id, 0), 1))
        )
        if ok_dist:
            reachable.append((rp, fs))
    if not reachable:
        return "distance"
    any_hulls_at_all = any(rem_s11.get(rp.planet_id, 0) > 0 for rp, _ in reachable)
    if not any_hulls_at_all:
        return "hulls"
    any_hull_and_slot = False
    for rp, _ in reachable:
        pid = rp.planet_id
        avail = rem_s11.get(pid, 0)
        if avail <= 0 or rem_slots.get(pid, 0) <= 0:
            continue
        qty = max(1, min(avail, math.ceil(rem_known / per_rec_cap))) if rem_known > 0 else min(avail, 2)
        cap = fleet_cargo_capacity({"s11": qty}, miner_spec_level=miner_spec)
        exp_rub = min(cap, rem_known if rem_known > 0 else DEFAULT_UNKNOWN_DEBRIS_RESOURCES)
        ok_dist, fs = _is_debris_reachable_for_planet(state, rp, nc, qty)
        if not ok_dist:
            continue
        rph = estimate_resource_per_hour(exp_rub, fs)
        eff_floor = effective_colony_harvest_floor(cfg, yardstick, pid)
        if eff_floor > 0.0 and rph < eff_floor - 1e-6:
            continue
        if cost_gate.rejects(known_debris=rem_known, exp_rubble=exp_rub, is_tutorial=False):
            continue
        any_hull_and_slot = True
        break
    if any_hull_and_slot:
        return "row_cap" if (can_exec_cfg and row_cap_active) else None
    if any(rem_slots.get(rp.planet_id, 0) <= 0 for rp, _ in reachable if rem_s11.get(rp.planet_id, 0) > 0):
        return "slots"
    return None


def _remaining_hulls_and_slots(
    state: GameState,
    actions: Sequence[PlannedAction],
    rec_planets: Sequence[PlanetState],
    slot_limits: Mapping[int, int],
) -> tuple[dict[int, int], dict[int, int], set[str], int, int]:
    ready_rec = [a for a in actions if a.executable_now and a.kind == "RECYCLE"]
    ready_harvest_count = sum(1 for a in actions if a.executable_now and a.kind in {"RECYCLE", "ATTACK"})
    ready_rec_coords = {
        nc for a in ready_rec if (nc := normalize_coords(extract_coords_from_text(str(a.target_name or ""))))
    }
    rem_s11 = {p.planet_id: max(0, coerce_int((p.ships or {}).get("s11", 0), 0)) for p in rec_planets}
    used_ready_slots: dict[int, int] = {}
    for a in actions:
        if not a.executable_now or a.kind in {"BUILD", "RESEARCH", "SHIPYARD", "SPY"}:
            continue
        pid = coerce_int(getattr(a, "planet_id", 0), 0)
        if pid > 0:
            used_ready_slots[pid] = used_ready_slots.get(pid, 0) + 1
        if a.kind == "RECYCLE" and pid in rem_s11:
            rem_s11[pid] = max(0, rem_s11[pid] - max(0, coerce_int(getattr(a, "target_level", 0), 0)))
    rem_slots = {
        p.planet_id: max(
            0,
            coerce_int(slot_limits.get(p.planet_id, 5), 5)
            - count_in_flight_fleets_for_planet(state, p)
            - used_ready_slots.get(p.planet_id, 0),
        )
        for p in state.planets
    }
    return rem_s11, rem_slots, ready_rec_coords, len(ready_rec), ready_harvest_count


def summarize_rubble_harvest(
    state: GameState | None,
    config: StrategyConfig | None = None,
    *,
    actions: Sequence[PlannedAction] = (),
    fleet_slot_limits_map: Mapping[int, int] | None = None,
    debris_query_stats: Mapping[str, object] | None = None,
    now_ts: float | None = None,
) -> dict[str, object]:
    """Summarize debris harvest funnel (`seen`, `kept`, and `dropped` reasons) for `plan_eval`."""
    q_drop_raw = debris_query_stats.get("dropped") if isinstance(debris_query_stats, Mapping) else None
    q_drop = q_drop_raw if isinstance(q_drop_raw, Mapping) else {}
    q_own = max(0, coerce_int(q_drop.get("own"), 0))
    q_distance = max(0, coerce_int(q_drop.get("distance"), 0))
    q_limit = max(0, coerce_int(q_drop.get("limit"), 0))

    dropped = {"own": q_own, "distance": q_distance, "limit": q_limit, "hulls": 0, "slots": 0, "row_cap": 0}
    if state is None or not getattr(state, "planets", ()):
        return {
            "seen": q_own + q_distance + q_limit,
            "kept": 0,
            "waves_planned": 0,
            "harvest_cap": 12,
            "dropped": dropped,
        }

    cfg = config or StrategyConfig()
    slot_limits = dict(fleet_slot_limits_map or fleet_slot_limits(state))
    rec_planets = [
        p
        for p in state.planets
        if normalize_planet_type(p) != "raid" and coerce_int((getattr(p, "ships", {}) or {}).get("s11", 0), 0) > 0
    ]
    attack_planets = [p for p in state.planets if _planet_attack_power(p) > 0]
    harvest_cap = min(12, max(5, 3 * max(len(attack_planets), len(rec_planets), 1)))
    rem_s11, rem_slots, ready_rec_coords, waves_planned, ready_harvest_count = _remaining_hulls_and_slots(
        state, actions, rec_planets, slot_limits
    )

    miner_spec = max(0, coerce_int((getattr(state, "specs", None) or {}).get("miner", 0), 0))
    per_rec_cap = max(1, fleet_cargo_capacity({"s11": 1}, miner_spec_level=miner_spec))
    inflight_s11_map = extract_in_flight_recycle_s11_by_coords(state, outbound_only=True)
    cost_gate = extract_recycle_cost_gate(state, cfg, ref_now=now_ts)
    yardstick = summarize_slot_yardstick(state, cfg, fleet_slot_limits=slot_limits)
    can_exec_cfg = bool(getattr(cfg, "allow_raids", False) or getattr(cfg, "allow_galaxy_scan", False))
    row_cap_active = ready_harvest_count >= harvest_cap

    kept = 0
    seen_coords: set[str] = set()
    for raw in getattr(state, "raid_targets", ()) or ():
        if not isinstance(raw, Mapping) or not bool(raw.get("has_debris", False)):
            continue
        nc = normalize_coords(str(raw.get("coords") or raw.get("target_coords") or ""))
        if not nc or nc in seen_coords:
            continue
        seen_coords.add(nc)
        if nc in ready_rec_coords:
            kept += 1
            continue
        raw_known = extract_target_debris_resources(raw)
        infl_s11 = inflight_s11_map.get(nc, 0)
        if infl_s11 < 0 or (infl_s11 > 0 and (raw_known <= 0 or raw_known <= infl_s11 * per_rec_cap)):
            continue
        rem_known = max(0, raw_known - infl_s11 * per_rec_cap) if infl_s11 > 0 else raw_known
        reason = _classify_unplanned_debris_target(
            state,
            cfg,
            rec_planets,
            nc,
            rem_known,
            rem_s11=rem_s11,
            rem_slots=rem_slots,
            per_rec_cap=per_rec_cap,
            miner_spec=miner_spec,
            cost_gate=cost_gate,
            yardstick=yardstick,
            can_exec_cfg=can_exec_cfg,
            row_cap_active=row_cap_active,
        )
        if reason is not None:
            dropped[reason] += 1

    seen = len(seen_coords) + q_own + q_distance + q_limit
    return {
        "seen": seen,
        "kept": kept,
        "waves_planned": waves_planned,
        "harvest_cap": harvest_cap,
        "dropped": dropped,
    }


__all__ = ["summarize_rubble_harvest"]
