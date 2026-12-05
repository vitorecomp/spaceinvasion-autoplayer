"""One-way `STATION` espionage probe (`s10`) seeding from surplus pool onto free-slot colonies."""

from __future__ import annotations

from collections.abc import Sequence
from collections.abc import Set as AbstractSet
import re

from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.combat.slot_yardstick import SlotYardstickSnapshot
from backend.core.account_end import resolve_remaining_end_hours
from backend.core.config import StrategyConfig
from backend.core.coords import extract_coords_from_text, extract_coords_parts
from backend.core.hostile_alerts import is_hostile_attack_alert, resolve_hostile_locked_planet_ids
from backend.core.hub_drain import PROBE_STATION_TAG
from backend.core.model import GameState, PlanetState, PlannedAction, is_in_flight_fleet_job, is_undersized_fresh_colony
from backend.core.open_price import open_price_night_pricing_scope
from backend.planner._starbase_counts import select_hub_planet
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int, _safe_strategy_str
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._hub_lender_reserve import resolve_now_ts
from backend.planner.heuristics._rubble_spread import colony_actual_free_slots, colony_free_slot_hours
from backend.planner.heuristics._station_rules import station_received_within_6h
from backend.planner.heuristics._transport_format import format_station_action

PROBE_STATION_DONOR_MIN_S10: int = 50
PROBE_STATION_DONOR_KEEP_S10: int = 40
PROBE_STATION_SEED_MIN: int = 15
PROBE_STATION_SEED_TARGET: int = 20
PROBE_STATION_MAX_COLONIES: int = 3
_MIN_FREE_SLOTS: int = 2
_MAX_DEPLOYS_PER_TICK: int = 2
_S10_STATION_RE = re.compile(r"\b(\d{1,9})\s*(?:x\s*)?(?:s10|(?:Espionage|Spy)\s+probes?)\b", re.IGNORECASE | re.ASCII)


def _inbound_station_s10_by_coords(state: GameState) -> dict[str, int]:
    out: dict[str, int] = {}
    for job in state.active_queues or ():
        if not is_in_flight_fleet_job(job):
            continue
        name = _safe_strategy_str(getattr(job, "name", ""))
        detail = _safe_strategy_str(getattr(job, "detail", ""))
        comb = f"{name} {detail}".lower()
        if ("station" not in comb and "one-way" not in comb) or "return" in detail.lower() or "↩" in name:
            continue
        qty = sum(max(0, _safe_strategy_int(m.group(1), 0)) for m in _S10_STATION_RE.finditer(f"{name} {detail}"))
        if qty <= 0:
            continue
        dest_part = name.split("→", 1)[1] if "→" in name else (name.split("->", 1)[1] if "->" in name else name)
        dest_c = normalize_coords(extract_coords_from_text(dest_part) or extract_coords_from_text(name))
        if dest_c:
            out[dest_c] = out.get(dest_c, 0) + qty
    return out


def _is_raid_colony(planet: PlanetState) -> bool:
    return _norm_planet_type(planet) == "raid" or "[rk]" in _safe_strategy_str(planet.name).lower()


def _probe_covered_galaxies(
    state: GameState,
    donor: PlanetState,
    inbound_map: dict[str, int],
    locked_pids: AbstractSet[int],
) -> set[int]:
    covered: set[int] = set()
    for p in state.planets or ():
        if p.planet_id in locked_pids or _norm_planet_type(p) == "asteroid":
            continue
        norm_p = normalize_coords(_safe_strategy_str(p.coords))
        if (parts := extract_coords_parts(norm_p)) is None:
            continue
        docked_s10 = max(0, _safe_strategy_int((p.ships or {}).get("s10", 0), 0))
        if p.planet_id == donor.planet_id or (docked_s10 + inbound_map.get(norm_p, 0)) >= PROBE_STATION_SEED_MIN:
            covered.add(parts[0])
    return covered


def _collect_probe_station_candidates(
    state: GameState,
    cfg: StrategyConfig,
    donor: PlanetState,
    *,
    locked_pids: AbstractSet[int],
    exclude_dest_pids: AbstractSet[int],
    existing_plan: Sequence[PlannedAction],
    yardstick: SlotYardstickSnapshot | None,
    rem_end_h: float | None,
    ref_now: float,
) -> tuple[int, list[tuple[float, int, float, PlanetState, int]], list[tuple[float, int, float, PlanetState, int]]]:
    inbound_map = _inbound_station_s10_by_coords(state)
    covered_galaxies = _probe_covered_galaxies(state, donor, inbound_map, locked_pids)
    min_fields = max(0, _safe_strategy_int(getattr(cfg, "min_colony_fields", 0), 0))
    specs = getattr(state, "specs", None)
    already_seeded = 0
    normal_cands: list[tuple[float, int, float, PlanetState, int]] = []
    raid_cands: list[tuple[float, int, float, PlanetState, int]] = []
    for p in state.planets or ():
        if p.planet_id == donor.planet_id or p.planet_id in locked_pids:
            continue
        if _norm_planet_type(p) == "asteroid":
            continue
        is_raid = _is_raid_colony(p)
        if not is_raid and is_undersized_fresh_colony(p, state, min_fields):
            continue
        docked = max(0, _safe_strategy_int((p.ships or {}).get("s10", 0), 0))
        norm_p = normalize_coords(_safe_strategy_str(p.coords))
        inbound = inbound_map.get(norm_p, 0)
        if docked + inbound >= PROBE_STATION_SEED_MIN:
            if not is_raid:
                already_seeded += 1
            continue
        if is_raid:
            p_parts = extract_coords_parts(norm_p)
            if p_parts is not None and p_parts[0] in covered_galaxies:
                continue
        if (
            inbound > 0
            or p.planet_id in exclude_dest_pids
            or station_received_within_6h(state, p, now_ts=ref_now)
            or any(
                a.kind == "STATION"
                and a.target_id == p.planet_id
                and "s10" in _safe_strategy_str(a.target_name).lower()
                for a in existing_plan
            )
        ):
            continue
        free_slots = colony_actual_free_slots(state, p, cfg, yardstick=yardstick)
        if free_slots < (1 if is_raid else _MIN_FREE_SLOTS):
            continue
        flight_s = estimate_fleet_flight_seconds(
            donor.coords,
            norm_p,
            {"s10": PROBE_STATION_SEED_TARGET},
            researches=state.researches,
            round_trip=False,
            specs=specs,
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        fsh = colony_free_slot_hours(state, p, cfg, yardstick=yardstick)
        entry = (-fsh, -free_slots, flight_s, p, max(0, PROBE_STATION_SEED_TARGET - docked))
        (raid_cands if is_raid else normal_cands).append(entry)
    normal_cands.sort(key=lambda item: (item[0], item[1], item[2], item[3].planet_id))
    raid_cands.sort(key=lambda item: (item[0], item[1], item[2], item[3].planet_id))
    return already_seeded, normal_cands, raid_cands


def plan_probe_stationing(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    exclude_dest_pids: AbstractSet[int] = frozenset(),
    gather_pids: AbstractSet[int] = frozenset(),
    yardstick: SlotYardstickSnapshot | None = None,
    now_ts: float | None = None,
) -> list[PlannedAction]:
    """Station `15-20` `s10` probes from surplus Hub/donor onto `2-3` non-raid free-slot colonies."""
    if not getattr(cfg, "allow_transport", False) or not getattr(cfg, "allow_multi_planet", True):
        return []
    if len(state.planets or ()) < 2 or (state.tutorial is not None and not state.tutorial.can_complete):
        return []
    if any(is_hostile_attack_alert(fa) for fa in (state.fleet_alerts or ())):
        return []
    ref_now = resolve_now_ts(state, now_ts)
    rem_end_h = resolve_remaining_end_hours(state, cfg, now_ts=ref_now)
    if rem_end_h is not None and rem_end_h <= 0.0:
        return []

    locked_pids = resolve_hostile_locked_planet_ids(state, now_ts=ref_now)
    hub_proto = select_hub_planet(state)
    hub_pid = int(hub_proto.planet_id) if hub_proto is not None else None
    donors = [
        p
        for p in (state.planets or ())
        if p.planet_id not in locked_pids
        and p.planet_id not in gather_pids
        and _safe_strategy_int((p.ships or {}).get("s10", 0), 0) >= PROBE_STATION_DONOR_MIN_S10
    ]
    if not donors:
        return []
    donor = max(
        donors,
        key=lambda p: (
            1 if p.planet_id == hub_pid else 0,
            _safe_strategy_int((p.ships or {}).get("s10", 0), 0),
            -p.planet_id,
        ),
    )
    surplus = max(0, _safe_strategy_int((donor.ships or {}).get("s10", 0), 0) - PROBE_STATION_DONOR_KEEP_S10)
    if surplus < PROBE_STATION_SEED_MIN:
        return []

    already_seeded, normal_cands, raid_cands = _collect_probe_station_candidates(
        state,
        cfg,
        donor,
        locked_pids=locked_pids,
        exclude_dest_pids=exclude_dest_pids,
        existing_plan=existing_plan,
        yardstick=yardstick,
        rem_end_h=rem_end_h,
        ref_now=ref_now,
    )
    remaining_normal = max(0, PROBE_STATION_MAX_COLONIES - already_seeded)
    picked = raid_cands[:_MAX_DEPLOYS_PER_TICK]
    slots_left = _MAX_DEPLOYS_PER_TICK - len(picked)
    if slots_left > 0 and remaining_normal > 0:
        picked.extend(normal_cands[: min(remaining_normal, slots_left)])
    if not picked:
        return []
    out: list[PlannedAction] = []
    with open_price_night_pricing_scope(bool(cfg.open_price_night_pricing), full_boost=bool(cfg.full_boost_enabled)):
        for _nfsh, _nfree, _fs, dest, need_qty in picked:
            qty = min(need_qty, surplus)
            if qty < PROBE_STATION_SEED_MIN:
                continue
            norm_dest = normalize_coords(_safe_strategy_str(dest.coords))
            out.append(
                format_station_action(
                    state, donor, dest, norm_dest, {"s10": qty}, station_tag=PROBE_STATION_TAG, now_ts=ref_now
                )
            )
            surplus -= qty
    return out


__all__ = ["plan_probe_stationing"]
