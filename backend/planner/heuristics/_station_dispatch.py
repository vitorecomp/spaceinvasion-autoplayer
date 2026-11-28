"""Helper functions for selecting `STATION` recipients, donors, and bundles."""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from backend.combat.flight import estimate_fleet_flight_seconds, normalize_coords
from backend.core._inflight import count_in_flight_ships_by_planet
from backend.core.config import StrategyConfig
from backend.core.hostile_alerts import resolve_hostile_locked_planet_ids
from backend.core.model import (
    GameState,
    PlanetState,
    extract_in_flight_station_dest_coords,
    is_undersized_fresh_colony,
)
from backend.planner.heuristics._common import _norm_planet_type, _safe_strategy_int
from backend.planner.heuristics._end_date import arrives_before_end
from backend.planner.heuristics._station_rules import (
    STATION_TARGET_S11_CAP,
    has_recycler_work,
    owned_combat_total,
    owned_recyclers,
    planet_has_combat_garrison,
    planet_rec_count,
    station_combat_keys,
    station_received_within_6h,
)
from backend.planner.heuristics._types import FLEET_BASE, WEAPONS_FACTORY, PlannedAction


def pick_station_donor(
    state: GameState,
    dest: PlanetState,
    norm_dest: str,
    donors: Sequence[PlanetState],
    donor_pool: Mapping[int, Mapping[str, int]],
    donor_keep_min: Mapping[int, Mapping[str, int]],
    *,
    want_rec_need: int,
    want_atk: bool,
    needy_atk_count: int,
    combat_keys: Sequence[str],
    rem_end_h: float | None = None,
) -> tuple[PlanetState, dict[str, int]] | None:
    """Pick the best donor hub with highest surplus ships (preferring shipyard hub & closest distance)."""
    best_donor: PlanetState | None = None
    best_bundle: dict[str, int] = {}
    best_key: tuple[int, int, float] = (0, 0, float("inf"))
    for d in donors:
        if d.planet_id == dest.planet_id:
            continue
        pool = donor_pool[d.planet_id]
        keep = donor_keep_min[d.planet_id]
        bundle: dict[str, int] = {}
        if want_rec_need > 0:
            surplus_rec = max(0, pool.get("s11", 0) - keep.get("s11", 2))
            rec_share = min(surplus_rec, want_rec_need)
            if rec_share >= 2:
                bundle["s11"] = rec_share
        if want_atk:
            for k in combat_keys:
                cur_k = pool.get(k, 0)
                min_k = keep.get(k, cur_k)
                surplus_k = max(0, cur_k - min_k)
                min_send_k = 2 if k in ("s1", "s2") else 3
                if surplus_k >= min_send_k:
                    share_k = min(
                        surplus_k,
                        max(min_send_k, cur_k // max(2, 1 + max(1, needy_atk_count))),
                    )
                    if share_k >= min_send_k:
                        bundle[k] = share_k
        if not bundle:
            continue
        flight_s = estimate_fleet_flight_seconds(
            d.coords, norm_dest, bundle, researches=state.researches, round_trip=False
        )
        if not arrives_before_end(flight_s, rem_end_h, round_trip=False):
            continue
        score_k = (-sum(bundle.values()), 0 if d.building_level(WEAPONS_FACTORY) >= 1 else 1, flight_s)
        if best_donor is None or score_k < best_key:
            best_donor = d
            best_bundle = bundle
            best_key = score_k
    return (best_donor, best_bundle) if (best_donor is not None and best_bundle) else None


def select_station_recipients_and_donors(
    state: GameState,
    cfg: StrategyConfig,
    *,
    existing_plan: Sequence[PlannedAction] = (),
    now_ts: float | None = None,
) -> tuple[list[PlanetState], list[PlanetState], dict[int, int], set[int]]:
    """Select eligible `STATION` recipients, donors, recycler needs, and combat-need planet IDs."""
    min_colony_fields = max(50, _safe_strategy_int(getattr(cfg, "min_colony_fields", 300), 300))
    blocked_pids = {
        p.planet_id for p in state.planets if is_undersized_fresh_colony(p, state, min_colony_fields)
    } | resolve_hostile_locked_planet_ids(state, now_ts=now_ts)
    eligible_planets = [p for p in state.planets if _norm_planet_type(p) != "raid" and p.planet_id not in blocked_pids]
    if len(eligible_planets) < 2:
        return [], [], {}, set()
    info = count_in_flight_ships_by_planet(state)
    in_flight_station_dests = extract_in_flight_station_dest_coords(state)
    combat_keys = station_combat_keys(cfg)
    atk_need_pids: set[int] = set()
    rec_need_by_pid: dict[int, int] = {}
    recipients: list[PlanetState] = []
    for p in eligible_planets:
        norm_p = normalize_coords(p.coords)
        if not norm_p or norm_p in in_flight_station_dests or p.building_level(FLEET_BASE) < 1:
            continue
        owned_s11 = owned_recyclers(state, p)
        want_rec_p = (
            owned_s11 < 2
            and not station_received_within_6h(state, p, now_ts=now_ts)
            and has_recycler_work(state, p, cfg, existing_plan=existing_plan)
        )
        rec_need = max(0, STATION_TARGET_S11_CAP - owned_s11) if want_rec_p else 0
        want_atk_p = bool(combat_keys) and not planet_has_combat_garrison(state, p, combat_keys, inflight_info=info)
        if want_atk_p:
            atk_need_pids.add(p.planet_id)
        if rec_need > 0 or want_atk_p:
            rec_need_by_pid[p.planet_id] = rec_need
            recipients.append(p)
    if not recipients:
        return [], [], {}, set()
    recipients.sort(
        key=lambda p: (
            -p.building_level(FLEET_BASE),
            owned_recyclers(state, p) + owned_combat_total(state, p, combat_keys, inflight_info=info),
            p.planet_id,
        )
    )
    donors = [
        p
        for p in eligible_planets
        if max(0, _safe_strategy_int(p.resources.spice, 0)) >= 500
        and not station_received_within_6h(state, p, now_ts=now_ts)
        and (
            planet_rec_count(p) >= 4
            or any(
                _safe_strategy_int((p.ships or {}).get(k, 0), 0) >= (4 if k in ("s1", "s2") else 6) for k in combat_keys
            )
        )
    ]
    return recipients, donors, rec_need_by_pid, atk_need_pids


__all__ = ["pick_station_donor", "select_station_recipients_and_donors"]
